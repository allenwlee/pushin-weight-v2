from __future__ import annotations

import json
from io import StringIO

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.management import call_command
from django.core.management.base import CommandError
from django.core.signing import salted_hmac
from django.test import Client, RequestFactory

from core.models import (
    Post,
    PostEnrichmentState,
    PostSynthesisDemand,
    PostSynthesisRateLimitBucket,
)
from monitor.views import _accept_synthesis_rate

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db(transaction=True)]


def _user():
    return get_user_model().objects.create_user(
        username="synthesis-owner", email="owner@example.com", password="test"
    )


def test_synthesis_demand_api_allows_public_home_csrf_and_rejects_missing_token():
    post = Post.objects.create(tweet_id="api-auth", text="Post")
    client = Client(enforce_csrf_checks=True)
    rejected = client.post(
        "/api/v2/post-synthesis-demands/",
        data=json.dumps({"post_ids": [post.pk], "reason": "visible"}),
        content_type="application/json",
        secure=True,
    )
    assert rejected.status_code == 403

    home = client.get("/?locale=en", secure=True)
    accepted = client.post(
        "/api/v2/post-synthesis-demands/",
        data=json.dumps({"post_ids": [post.pk], "reason": "visible"}),
        content_type="application/json",
        secure=True,
        HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value,
        HTTP_REFERER="https://testserver/?locale=en",
    )

    assert home.status_code == 200
    assert accepted.status_code == 200
    assert PostSynthesisDemand.objects.get(post=post).request_count == 1


def test_synthesis_demand_api_creates_once_and_poll_only_does_not_mutate():
    user = _user()
    post = Post.objects.create(tweet_id="api-demand", text="Post")
    client = Client()
    client.force_login(user)

    created = client.post(
        "/api/v2/post-synthesis-demands/",
        data=json.dumps({"post_ids": [post.pk], "reason": "visible"}),
        content_type="application/json",
        secure=True,
    )
    polled = client.post(
        "/api/v2/post-synthesis-demands/",
        data=json.dumps(
            {"post_ids": [post.pk], "reason": "visible", "poll_only": True}
        ),
        content_type="application/json",
        secure=True,
    )

    assert created.status_code == 200
    assert created.json()["results"][0]["status"] == "pending"
    assert polled.status_code == 200
    assert PostSynthesisDemand.objects.get().request_count == 1


def test_synthesis_demand_refresh_returns_one_complete_pending_projection():
    post = Post.objects.create(tweet_id="api-pending-projection", text="Bonjour", lang_detected=None)
    PostEnrichmentState.objects.create(
        post=post, translation_requested=True, translation_status="pending", classification_status="pending"
    )
    client = Client()
    created = client.post(
        "/api/v2/post-synthesis-demands/",
        data=json.dumps({"post_ids": [post.pk], "reason": "visible", "locale": "en"}),
        content_type="application/json",
        secure=True,
    )
    assert created.status_code == 200
    badges = created.json()["results"][0]["processing_badges"]
    assert len([badge for badge in badges if badge["state"] == "pending"]) == 1
    assert badges[0]["position"] == "language"
    assert badges[0]["message"] == "Language, translation, analysis and commentary pending (1-15 min. est.)"

    PostEnrichmentState.objects.filter(post=post).update(
        translation_status="failed", classification_status="succeeded"
    )
    polled = client.post(
        "/api/v2/post-synthesis-demands/",
        data=json.dumps({"post_ids": [post.pk], "reason": "visible", "locale": "en", "poll_only": True}),
        content_type="application/json",
        secure=True,
    )
    assert polled.status_code == 200
    badges = polled.json()["results"][0]["processing_badges"]
    assert [badge["state"] for badge in badges] == ["pending", "failed"]
    assert badges[0]["position"] == "meta"
    assert polled.json()["results"][0]["language_inspection"] == "Language detection failed"


def test_synthesis_demand_api_rejects_unknown_post_and_oversized_batch():
    client = Client()
    client.force_login(_user())

    unknown = client.post(
        "/api/v2/post-synthesis-demands/",
        data=json.dumps({"post_ids": ["missing"], "reason": "visible"}),
        content_type="application/json",
        secure=True,
    )
    oversized = client.post(
        "/api/v2/post-synthesis-demands/",
        data=json.dumps(
            {"post_ids": [f"post-{index}" for index in range(21)], "reason": "visible"}
        ),
        content_type="application/json",
        secure=True,
    )

    assert unknown.status_code == 404
    assert oversized.status_code == 400
    assert not PostSynthesisDemand.objects.exists()


def test_database_rate_limit_is_atomic_per_identity_bucket():
    user = _user()
    request = RequestFactory().post("/api/v2/post-synthesis-demands/")
    request.user = user
    request.META["REMOTE_ADDR"] = "127.0.0.1"

    assert _accept_synthesis_rate(request, cost=119)
    assert _accept_synthesis_rate(request, cost=1)
    assert not _accept_synthesis_rate(request, cost=1)
    assert sorted(
        PostSynthesisRateLimitBucket.objects.values_list("count", flat=True)
    ) == [
        120,
        120,
    ]
    assert set(
        PostSynthesisRateLimitBucket.objects.values_list("scope_hash", flat=True)
    ) == {
        salted_hmac(
            "post-synthesis-rate-limit",
            identity,
            algorithm="sha256",
        ).hexdigest()
        for identity in (f"user:{user.pk}", "ip:127.0.0.1")
    }


def test_database_rate_limit_uses_only_ip_for_anonymous_visitors():
    request = RequestFactory().post("/api/v2/post-synthesis-demands/")
    request.user = AnonymousUser()
    request.META["REMOTE_ADDR"] = "127.0.0.2"

    assert _accept_synthesis_rate(request, cost=1)
    assert list(
        PostSynthesisRateLimitBucket.objects.values_list("scope_hash", flat=True)
    ) == [
        salted_hmac(
            "post-synthesis-rate-limit",
            "ip:127.0.0.2",
            algorithm="sha256",
        ).hexdigest()
    ]


def test_management_command_uses_the_shared_demand_and_poll_shape():
    post = Post.objects.create(tweet_id="command-demand", text="Post")
    created_out = StringIO()
    call_command("request_post_synthesis", post.pk, "--json", stdout=created_out)
    polled_out = StringIO()
    call_command(
        "request_post_synthesis",
        post.pk,
        "--poll-only",
        "--json",
        stdout=polled_out,
    )

    created = json.loads(created_out.getvalue())
    polled = json.loads(polled_out.getvalue())
    demand = PostSynthesisDemand.objects.get()

    assert created == polled
    assert created["results"][0]["post_id"] == post.pk
    assert created["results"][0]["status"] == "pending"
    assert demand.reason == PostSynthesisDemand.Reason.OPERATOR
    assert demand.request_count == 1


def test_management_command_rejects_unknown_post_without_demand():
    with pytest.raises(CommandError, match="unknown post IDs"):
        call_command("request_post_synthesis", "missing")
    assert not PostSynthesisDemand.objects.exists()


def test_mixed_reason_demands_dedupes_to_highest_priority_and_preserves_expiry(client):
    from datetime import timedelta

    p_vis = Post.objects.create(tweet_id="mix-vis", text="Visible post")
    p_look = Post.objects.create(tweet_id="mix-look", text="Lookahead post")
    p_dup = Post.objects.create(tweet_id="mix-dup", text="Duplicate post")

    res = client.post(
        "/api/v2/post-synthesis-demands/",
        data=json.dumps({
            "demands": [
                {"post_id": p_look.pk, "reason": "lookahead"},
                {"post_id": p_vis.pk, "reason": "visible"},
                {"post_id": p_dup.pk, "reason": "lookahead"},
                {"post_id": p_dup.pk, "reason": "expanded"},
            ],
            "poll_only": False,
            "locale": "en",
        }),
        content_type="application/json",
        secure=True,
    )
    assert res.status_code == 200
    result_ids = [r["post_id"] for r in res.json()["results"]]
    assert result_ids == [p_look.pk, p_vis.pk, p_dup.pk]

    demands = {d.post_id: d for d in PostSynthesisDemand.objects.filter(post_id__in=result_ids)}
    assert demands[p_look.pk].reason == "lookahead"
    assert demands[p_vis.pk].reason == "visible"
    assert demands[p_dup.pk].reason == "expanded"
    # Visible/expanded keep longer expiry (~120m) than lookahead (~15m).
    assert demands[p_vis.pk].expires_at > demands[p_look.pk].expires_at + timedelta(minutes=60)
    assert demands[p_dup.pk].expires_at > demands[p_look.pk].expires_at + timedelta(minutes=60)


def test_mixed_reason_demands_validation_rejects_bad_payloads(client):
    for payload in (
        {"demands": "not-a-list"},
        {"demands": [{"post_id": "", "reason": "visible"}]},
        {"demands": [{"post_id": "p1", "reason": "operator"}]},
        {"demands": [{"post_id": f"p-{i}", "reason": "visible"} for i in range(21)]},
    ):
        res = client.post(
            "/api/v2/post-synthesis-demands/",
            data=json.dumps(payload),
            content_type="application/json",
            secure=True,
        )
        assert res.status_code == 400

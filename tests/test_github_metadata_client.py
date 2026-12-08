"""GitHub requests stay public, bounded and on the admitted endpoint."""

import base64

import httpx
import pytest

from core.github_metadata_client import GitHubMetadataClient
from scripts.benchmark_download_collector.sources import Budget, SourceError


def client(handler, **limits):
    return GitHubMetadataClient(
        Budget(httpx.Client(transport=httpx.MockTransport(handler)), **limits)
    )


def test_page_retains_native_ids_and_checked_next_link():
    calls = []

    def response(request):
        calls.append(request)
        return httpx.Response(
            200,
            json=[{"id": 123}],
            headers={
                "Link": '<https://api.github.com/orgs/publisher/repos?page=2&per_page=100>; rel="next"',
                "ETag": '"revision"',
            },
        )

    result = client(response).repositories("publisher", "organization")
    assert result.payload == [{"id": 123}]
    assert result.next_url.endswith("page=2&per_page=100")
    assert result.etag == '"revision"'
    assert "authorization" not in calls[0].headers
    assert calls[0].headers["user-agent"] == "PushinWeight-public-metadata"


def test_untrusted_pagination_cannot_receive_credentials():
    sent = []

    def response(request):
        sent.append(request)
        return httpx.Response(
            200,
            json=[],
            headers={"Link": '<https://example.com/repos?page=2>; rel="next"'},
        )

    with pytest.raises(ValueError, match="pagination"):
        client(response).repositories("publisher", "organization")
    assert len(sent) == 1


def test_304_preserves_conditional_state_and_rate_limit_has_cooldown():
    def response(request):
        assert request.headers["if-none-match"] == '"known"'
        return httpx.Response(304, headers={"ETag": '"known"'})

    result = client(response).repositories("publisher", "organization", etag='"known"')
    assert result.status == 304 and result.payload is None
    result = client(
        lambda _: httpx.Response(429, headers={"Retry-After": "300"})
    ).repositories("publisher", "organization")
    assert result.retry_at is not None and result.status == 429


def test_request_and_total_byte_budgets_are_enforced():
    reader = client(lambda _: httpx.Response(200, json=[]), max_requests=1)
    reader.repositories("publisher", "organization")
    with pytest.raises(SourceError, match="request_cap"):
        reader.repositories("publisher", "organization")
    reader = client(
        lambda _: httpx.Response(200, json={"value": "x" * 20}), max_bytes=50
    )
    reader.repository("publisher/model")
    with pytest.raises(SourceError, match="response_size_cap"):
        reader.repository("publisher/model")


def test_file_reads_require_pinned_revision_and_allowlisted_small_metadata():
    reader = client(lambda _: httpx.Response(200, json={}))
    with pytest.raises(ValueError, match="revision"):
        reader.file("publisher/model", "README.md", "main")
    with pytest.raises(ValueError, match="metadata"):
        reader.file("publisher/model", "weights.safetensors", "a" * 40)


@pytest.mark.parametrize("filename,size", [
    ("README.md", 256 * 1024 + 1),
    ("config.json", 128 * 1024 + 1),
])
def test_metadata_file_byte_limits_reject_oversized_documents(filename, size):
    body = base64.b64encode(b"x" * size).decode()
    reader = client(lambda _: httpx.Response(200, json={
        "type": "file", "encoding": "base64", "size": size, "content": body,
    }))
    with pytest.raises(ValueError, match="small metadata response"):
        reader.file("publisher/model", filename, "a" * 40)


@pytest.mark.parametrize("kind", ["commits", "releases", "tags"])
def test_event_pagination_follows_verified_native_repository_id(kind):
    sent = []
    continuation = f"https://api.github.com/repositories/123/{kind}?page=2"

    def response(request):
        sent.append(str(request.url))
        return httpx.Response(
            200,
            json=[],
            headers={} if len(sent) == 2 else {"Link": f'<{continuation}>; rel="next"'},
        )

    reader = client(response)
    first = reader.events("publisher/model", kind, repository_id=123)
    assert first.next_url == continuation
    reader.events("publisher/model", kind, repository_id=123, next_url=first.next_url)
    assert sent[1] == continuation


@pytest.mark.parametrize(
    "continuation",
    [
        "https://api.github.com/repositories/124/commits?page=2",
        "https://api.github.com/repositories/123/releases?page=2",
        "https://api.github.com/repos/publisher/other/commits?page=2",
        "https://example.com/repositories/123/commits?page=2",
        "https://user:password@api.github.com/repositories/123/commits?page=2",
        "https://api.github.com/repositories/123/commits?unexpected=value",
        "https://api.github.com/repositories/123/commits?page=2&page=3",
    ],
)
def test_event_continuation_cannot_change_verified_scope_or_receive_credentials(
    continuation,
):
    sent = []

    def response(request):
        sent.append(request)
        return httpx.Response(
            200, json=[], headers={"Link": f'<{continuation}>; rel="next"'}
        )

    reader = client(response)
    reader.key = "test-only-key"
    with pytest.raises(ValueError, match="pagination"):
        reader.events("publisher/model", "commits", repository_id=123)
    assert len(sent) == 1
    with pytest.raises(ValueError):
        reader.events(
            "publisher/model", "commits", repository_id=123, next_url=continuation
        )
    assert len(sent) == 1


def test_numeric_event_pagination_requires_native_identity_and_positive_integer():
    sent = []

    def response(request):
        sent.append(request)
        return httpx.Response(
            200,
            json=[],
            headers={
                "Link": '<https://api.github.com/repositories/123/commits?page=2>; rel="next"'
            },
        )

    reader = client(response)
    with pytest.raises(ValueError, match="pagination"):
        reader.events("publisher/model", "commits")
    for identity in [True, 0, -1, "123"]:
        with pytest.raises(ValueError, match="repository ID"):
            reader.events("publisher/model", "commits", repository_id=identity)
    assert len(sent) == 1


def test_release_asset_metadata_pagination_pins_repository_and_release():
    sent = []
    next_url = "https://api.github.com/repositories/123/releases/5/assets?page=2"

    def response(request):
        sent.append(request)
        return httpx.Response(
            200,
            json=[{"id": 501}],
            headers={} if len(sent) > 1 else {"Link": f'<{next_url}>; rel="next"'},
        )

    reader = client(response)
    first = reader.release_assets("publisher/family", 5, repository_id=123)
    assert first.next_url == next_url
    reader.release_assets("publisher/family", 5, repository_id=123, next_url=next_url)
    assert len(sent) == 2 and all(
        r.headers["accept"] == "application/vnd.github+json" for r in sent
    )
    for invalid in (
        next_url.replace("123", "124"),
        next_url.replace("/5/", "/6/"),
        "https://downloads.example.com/weights.bin",
    ):
        with pytest.raises(ValueError):
            reader.release_assets(
                "publisher/family", 5, repository_id=123, next_url=invalid
            )
    assert len(sent) == 2

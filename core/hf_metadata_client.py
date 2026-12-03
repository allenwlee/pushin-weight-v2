"""Public HF metadata only, with one budget for every physical request.

No implicit credentials, SDK retries, repository files, or inference calls.
Responses remain JSON objects so new provider fields survive collection.
"""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

API = "https://huggingface.co/api"
INVENTORY_VERSION = "hf-model-metadata-v1"
REPO_ID = re.compile(
    r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,63}/[A-Za-z0-9_][A-Za-z0-9._-]{0,95}$"
)
NAMESPACE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,63}$")
EXPAND_FIELDS = (
    "author",
    "baseModels",
    "cardData",
    "childrenModelCount",
    "config",
    "createdAt",
    "disabled",
    "downloads",
    "downloadsAllTime",
    "evalResults",
    "gated",
    "gguf",
    "inference",
    "inferenceProviderMapping",
    "lastModified",
    "library_name",
    "likes",
    "mask_token",
    "model-index",
    "pipeline_tag",
    "private",
    "safetensors",
    "sha",
    "siblings",
    "spaces",
    "tags",
    "transformersInfo",
    "trendingScore",
    "widgetData",
    "usedStorage",
    "resourceGroup",
)


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _commit_page_parameters(token: str) -> dict[str, str] | None:
    """Decode a bounded checkpoint token, never a provider-supplied URL."""
    match = re.fullmatch(
        r"hf-commits-page:v1:([1-9][0-9]{0,5}):([1-9][0-9]{0,2})", token
    )
    if match and int(match[1]) <= 100000 and int(match[2]) <= 100:
        return {"p": match[1], "limit": match[2]}
    return None


@dataclass
class MetadataResponse:
    outcome: str
    payload: Any = None
    next_cursor: str | None = None
    attempts: list[dict[str, Any]] = field(default_factory=list)


class HFMetadataClient:
    def __init__(
        self,
        client: httpx.Client,
        *,
        max_requests: int,
        max_seconds: float,
        max_bytes: int = 16 * 1024 * 1024,
        max_total_bytes: int | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        if (
            max_requests < 1
            or not math.isfinite(max_seconds)
            or max_seconds <= 0
            or max_bytes < 1
            or max_total_bytes is not None
            and max_total_bytes < 1
        ):
            raise ValueError("HF request, time, and size budgets must be positive")
        self.client = client
        self.max_requests = max_requests
        self.max_seconds = max_seconds
        self.max_bytes = max_bytes
        self.max_total_bytes = max_total_bytes
        self.bytes_received = 0
        self.sleep = sleep
        self.clock = clock
        self.started = clock()
        self.deadline = self.started + max_seconds
        self.requests = 0
        self.retries = 0
        self.on_attempt = None
        self.on_result = None
        self.capture = None
        self.collection_scope = None

    @property
    def stop_reason(self) -> str | None:
        if self.requests >= self.max_requests:
            return "request_cap"
        if self.clock() >= self.deadline:
            return "time_cap"
        if (
            self.max_total_bytes is not None
            and self.bytes_received >= self.max_total_bytes
        ):
            return "response_size_cap"
        return None

    def _get(self, path: str, params: Any = None) -> MetadataResponse:
        attempts: list[dict[str, Any]] = []
        for attempt_number in range(3):
            if reason := self.stop_reason:
                return MetadataResponse(reason, attempts=attempts)
            envelope = {
                "endpoint": f"{API}{path}",
                "parameters": params,
                "attempted_at": utc_now(),
                "http_status": None,
                "outcome": "pending",
                "payload": None,
                "inventory_version": INVENTORY_VERSION,
            }
            self.requests += 1
            self.retries += int(attempt_number > 0)
            if self.on_attempt:
                self.on_attempt(envelope)
            delay = float(2**attempt_number)
            transient = False
            captured_body = None
            bytes_before = self.bytes_received
            receipt = None
            try:
                # Explicit auth=None defeats client-level auth. Never inherit
                # authorization headers even from an injected caller's client.
                request = httpx.Request(
                    "GET",
                    f"{API}{path}",
                    params=params,
                    headers={
                        "Accept": "application/json",
                        "User-Agent": "PushinWeight-public-metadata",
                    },
                    extensions={
                        "timeout": httpx.Timeout(
                            min(30.0, max(0.001, self.deadline - self.clock()))
                        ).as_dict()
                    },
                )
                if self.capture:
                    receipt = self.capture.start(self.collection_scope, str(request.url))
                    envelope["collection_request_id"] = str(receipt.pk)
                with closing(
                    self.client.send(
                        request, stream=True, auth=None, follow_redirects=False
                    )
                ) as response:
                    envelope["http_status"] = response.status_code
                    if response.status_code == 200:
                        chunks = bytearray()
                        for chunk in response.iter_bytes():
                            self.bytes_received += len(chunk)
                            if self.clock() >= self.deadline:
                                envelope["outcome"] = "time_cap"
                                break
                            if (
                                len(chunks) + len(chunk) > self.max_bytes
                                or self.max_total_bytes is not None
                                and self.bytes_received > self.max_total_bytes
                            ):
                                envelope["outcome"] = "response_size_cap"
                                break
                            chunks.extend(chunk)
                        else:
                            try:
                                envelope["payload"] = json.loads(chunks)
                                envelope["outcome"] = "ok"
                            except (ValueError, UnicodeDecodeError):
                                envelope["outcome"] = "malformed"
                        envelope["link"] = response.headers.get("link", "")
                        captured_body = bytes(chunks)
                    else:
                        envelope["outcome"] = {
                            401: "unauthorized",
                            403: "forbidden",
                            404: "not_found",
                            429: "throttled",
                        }.get(
                            response.status_code,
                            "redirect"
                            if response.is_redirect
                            else f"http_{response.status_code}",
                        )
                        transient = (
                            response.status_code == 429 or response.status_code >= 500
                        )
                        delay = self._retry_delay(
                            response.headers.get("retry-after"), delay
                        )
                        if response.status_code == 429:
                            # HF advertises reset seconds in RateLimit, often
                            # without Retry-After. Respect both when present.
                            resets = re.findall(
                                r"(?:^|;)\s*t=(\d+)",
                                response.headers.get("ratelimit", ""),
                            )
                            if resets:
                                delay = max(delay, max(map(int, resets)) + 1)
                            envelope["rate_limit"] = response.headers.get(
                                "ratelimit", ""
                            )
                        # Retain bounded error evidence too. An HTML error page
                        # is an HTTP failure, not a JSON-success parsing failure.
                        body = bytearray()
                        for chunk in response.iter_bytes():
                            self.bytes_received += len(chunk)
                            if (
                                len(body) + len(chunk) > self.max_bytes
                                or self.max_total_bytes is not None
                                and self.bytes_received > self.max_total_bytes
                                or self.clock() >= self.deadline
                            ):
                                envelope["error_body_truncated"] = True
                                break
                            body.extend(chunk)
                        else:
                            try:
                                envelope["payload"] = json.loads(body)
                            except ValueError:
                                pass
                        captured_body = bytes(body)
            except httpx.HTTPError:
                envelope["outcome"] = "request_error"
                transient = True
            envelope["observed_at"] = utc_now()
            if transient:
                envelope["retry_delay_seconds"] = delay
            if receipt:
                if envelope["http_status"] is not None:
                    self.capture.received(receipt, body=captured_body, status=envelope["http_status"], response_bytes=self.bytes_received - bytes_before)
                else:
                    self.capture.failed(receipt)
            if self.on_result:
                self.on_result(envelope, captured_body, self.bytes_received - bytes_before)
            attempts.append(envelope)
            if not transient or attempt_number == 2:
                return MetadataResponse(
                    str(envelope["outcome"]), envelope["payload"], attempts=attempts
                )
            if reason := self.stop_reason:
                return MetadataResponse(reason, attempts=attempts)
            if delay >= self.deadline - self.clock():
                return MetadataResponse("time_cap", attempts=attempts)
            self.sleep(delay)
        raise AssertionError("unreachable")

    @staticmethod
    def _retry_delay(value: str | None, default: float) -> float:
        if not value:
            return default
        try:
            return max(0.0, float(value))
        except ValueError:
            try:
                return max(
                    0.0,
                    (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds(),
                )
            except (ValueError, TypeError, OverflowError):
                return default

    def namespace_info(self, namespace: str) -> MetadataResponse:
        if not NAMESPACE.fullmatch(namespace):
            return MetadataResponse("malformed")
        result = self._get(f"/organizations/{namespace}/overview")
        if result.outcome == "not_found":
            user = self._get(f"/users/{namespace}/overview")
            user.attempts = result.attempts + user.attempts
            result = user
        if result.outcome == "ok":
            payload = result.payload
            name = (
                (
                    payload.get("name")
                    or payload.get("user")
                    or payload.get("organization")
                )
                if isinstance(payload, dict)
                else None
            )
            if not isinstance(name, str) or name.casefold() != namespace.casefold():
                result.outcome = "identity_mismatch"
        return result

    def organization_socials(self, namespace: str) -> MetadataResponse:
        """Capture organization or individual self-reported links within this budget."""
        if not NAMESPACE.fullmatch(namespace):
            return MetadataResponse("malformed")
        result = self._get(f"/organizations/{namespace}/socials")
        identity_field = "org"
        if result.outcome == "not_found":
            user = self._get(f"/users/{namespace}/socials")
            user.attempts = result.attempts + user.attempts
            result = user
            identity_field = "user"
        if result.outcome == "ok":
            payload = result.payload
            if (not isinstance(payload, dict)
                    or str(payload.get(identity_field) or "").casefold() != namespace.casefold()
                    or ("user" if identity_field == "org" else "org") in payload
                    or not isinstance(payload.get("socialHandles"), dict)):
                result.outcome = "identity_mismatch"
        return result

    def search_models(self, term: str, *, limit: int = 10, cursor: str | None = None) -> MetadataResponse:
        """Fetch one bounded page of public model leads, without asserting ownership."""
        if (
            not isinstance(term, str)
            or not term.strip()
            or term != term.strip()
            or len(term) > 256
            or type(limit) is not int
            or not 1 <= limit <= 100
            or cursor is not None and (
                not isinstance(cursor, str) or not cursor or len(cursor) > 4096
                or any(ord(char) < 32 for char in cursor)
            )
        ):
            return MetadataResponse("malformed")
        params = {"search": term, "limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        result = self._get("/models", params)
        if result.outcome != "ok":
            return result
        if not isinstance(result.payload, list) or len(result.payload) > limit:
            result.outcome = "malformed"
            return result
        for item in result.payload:
            if outcome := self._identity_outcome(item):
                result.outcome = outcome
                return result
        link = result.attempts[-1].get("link", "")
        response = httpx.Response(200, headers={"link": link})
        next_link = response.links.get("next")
        if next_link:
            url = urlparse(next_link.get("url", ""))
            values = parse_qs(url.query).get("cursor", [])
            if (
                url.scheme != "https"
                or url.netloc != "huggingface.co"
                or url.path != "/api/models"
                or url.fragment
                or len(values) != 1
                or not values[0]
                or len(values[0]) > 4096
                or any(ord(char) < 32 for char in values[0])
            ):
                result.outcome = "invalid_continuation"
            else:
                result.next_cursor = values[0]
        elif "next" in link:
            result.outcome = "invalid_continuation"
        return result

    def list_page(
        self,
        namespace: str,
        cursor: str | None = None,
        *,
        limit: int = 100,
        sort: str = "lastModified",
    ) -> MetadataResponse:
        if (
            not NAMESPACE.fullmatch(namespace)
            or not 1 <= limit <= 100
            or sort not in {"lastModified", "createdAt"}
        ):
            return MetadataResponse("malformed")
        params = {
            "author": namespace,
            "full": "true",
            "limit": limit,
            "sort": sort,
            "direction": -1,
        }
        if cursor:
            params["cursor"] = cursor
        result = self._get("/models", params)
        if result.outcome != "ok":
            return result
        if not isinstance(result.payload, list):
            result.outcome = "malformed"
            return result
        for item in result.payload:
            if outcome := self._identity_outcome(item, namespace=namespace):
                result.outcome = outcome
                return result
        link = result.attempts[-1].get("link", "")
        # httpx parses the rel attributes; only the cursor is accepted from the
        # provider URL. All author/filter parameters stay under our control.
        response = httpx.Response(200, headers={"link": link})
        next_link = response.links.get("next")
        if next_link:
            url = urlparse(next_link.get("url", ""))
            values = parse_qs(url.query).get("cursor", [])
            if (
                url.scheme != "https"
                or url.netloc != "huggingface.co"
                or url.path != "/api/models"
                or url.fragment
                or len(values) != 1
                or not values[0]
            ):
                result.outcome = "invalid_continuation"
            else:
                result.next_cursor = values[0]
        elif "next" in link:
            result.outcome = "invalid_continuation"
        return result

    def history_page(
        self, repo_id: str, revision: str, kind: str, cursor: str | None = None,
        *, repo_type: str = "model",
    ) -> MetadataResponse:
        """Public commit/tree metadata at one immutable revision; no blobs."""
        if (
            not REPO_ID.fullmatch(repo_id)
            or not re.fullmatch(r"[0-9a-f]{40}", revision)
            or kind not in {"commits", "tree"}
            or repo_type not in {"model", "dataset"}
        ):
            return MetadataResponse("malformed")
        path = f"/{repo_type}s/{repo_id}/{kind}/{revision}"
        params = {"recursive": "true", "expand": "true"} if kind == "tree" else {}
        page = None
        if cursor:
            if not isinstance(cursor, str) or len(cursor) > 8192:
                return MetadataResponse("invalid_continuation")
            if cursor.startswith("hf-commits-page:"):
                page = _commit_page_parameters(cursor)
                if kind != "commits" or page is None:
                    return MetadataResponse("invalid_continuation")
                params.update(page)
            else:
                params["cursor"] = cursor
        result = self._get(path, params)
        if result.outcome != "ok":
            return result
        if not isinstance(result.payload, list):
            result.outcome = "malformed"
            return result
        for row in result.payload:
            if (
                not isinstance(row, dict)
                or kind == "commits"
                and not re.fullmatch(r"[0-9a-f]{40}", str(row.get("id", "")))
            ):
                result.outcome = "malformed"
                return result
            if kind == "tree" and (
                not isinstance(row.get("path"), str)
                or row.get("type") not in {"file", "directory"}
            ):
                result.outcome = "malformed"
                return result
        link = result.attempts[-1].get("link", "")
        response = httpx.Response(200, headers={"link": link})
        next_link = response.links.get("next")
        if next_link:
            try:
                parsed = urlparse(next_link.get("url", ""))
                query = parse_qs(
                    parsed.query,
                    keep_blank_values=True,
                    strict_parsing=True,
                    max_num_fields=10,
                )
            except ValueError:
                result.outcome = "invalid_continuation"
                return result
            relations = re.findall(
                r';\s*rel\s*=\s*(?:"([^"]*)"|([^;,\s]+))', link
            )
            if (
                parsed.scheme != "https"
                or parsed.netloc != "huggingface.co"
                or parsed.path != "/api" + path
                or parsed.params
                or parsed.fragment
                or sum("next" in (quoted or bare).split() for quoted, bare in relations)
                != 1
            ):
                result.outcome = "invalid_continuation"
                return result
            if kind == "commits" and set(query) == {"p", "limit"}:
                if any(len(values) != 1 for values in query.values()):
                    result.outcome = "invalid_continuation"
                    return result
                token = f'hf-commits-page:v1:{query["p"][0]}:{query["limit"][0]}'
                next_page = _commit_page_parameters(token)
                if (
                    next_page is None
                    or cursor is not None
                    and page is None
                    or int(next_page["p"]) != (int(page["p"]) + 1 if page else 1)
                    or page is not None
                    and next_page["limit"] != page["limit"]
                ):
                    result.outcome = "invalid_continuation"
                else:
                    result.next_cursor = token
            else:
                values = query.get("cursor", [])
                if (
                    len(values) != 1
                    or not values[0]
                    or len(values[0]) > 8192
                    or values[0].startswith("hf-commits-page:")
                    or values[0] == cursor
                    or page is not None
                    or "p" in query
                    or kind == "commits"
                    and "limit" in query
                ):
                    result.outcome = "invalid_continuation"
                else:
                    result.next_cursor = values[0]
        elif "next" in link:
            result.outcome = "invalid_continuation"
        return result

    def download_counts(self, repo_id: str) -> MetadataResponse:
        """Read public rolling-30-day/all-time counters without model files."""
        if not REPO_ID.fullmatch(repo_id):
            return MetadataResponse("malformed")
        result = self._get(
            f"/models/{repo_id}",
            [
                ("expand", "downloads"),
                ("expand", "downloadsAllTime"),
                ("expand", "likes"),
            ],
        )
        if result.outcome == "ok":
            result.outcome = (
                self._identity_outcome(result.payload, repo_id=repo_id) or "ok"
            )
        return result

    def account_counts(self, identifier: str, account_kind: str) -> MetadataResponse:
        if not NAMESPACE.fullmatch(identifier) or account_kind not in {
            "organization",
            "individual",
        }:
            return MetadataResponse("malformed")
        path_kind = "organizations" if account_kind == "organization" else "users"
        result = self._get(f"/{path_kind}/{identifier}/overview", [])
        if result.outcome == "ok":
            payload = result.payload
            if not isinstance(payload, dict):
                result.outcome = "malformed"
            else:
                name = (
                    payload.get("name")
                    or payload.get("user")
                    or payload.get("organization")
                )
                if (
                    not isinstance(name, str)
                    or name.casefold() != identifier.casefold()
                ):
                    result.outcome = "identity_mismatch"
        return result

    def model_group(self, repo_id: str, group: str) -> MetadataResponse:
        if not REPO_ID.fullmatch(repo_id):
            return MetadataResponse("malformed")
        if group == "detail":
            params = [("blobs", "true"), ("securityStatus", "true")]
        elif group == "expanded":
            params = [("expand", name) for name in EXPAND_FIELDS]
        else:
            raise ValueError("unknown HF metadata group")
        result = self._get(f"/models/{repo_id}", params)
        if group == "expanded" and result.outcome == "http_400":
            fallback = self._get(
                f"/models/{repo_id}",
                [
                    ("expand", name)
                    for name in (
                        "author",
                        "sha",
                        "private",
                        "downloads",
                        "likes",
                        "tags",
                        "cardData",
                    )
                ],
            )
            fallback.attempts = result.attempts + fallback.attempts
            if fallback.outcome == "ok":
                fallback.outcome = (
                    self._identity_outcome(fallback.payload, repo_id=repo_id)
                    or "partial_expansion"
                )
            return fallback
        if result.outcome == "ok":
            result.outcome = (
                self._identity_outcome(result.payload, repo_id=repo_id) or "ok"
            )
        return result

    @staticmethod
    def _identity_outcome(
        payload: Any, *, repo_id: str | None = None, namespace: str | None = None
    ) -> str | None:
        if not isinstance(payload, dict):
            return "malformed"
        returned_id = payload.get("id") or payload.get("modelId")
        if not isinstance(returned_id, str) or not REPO_ID.fullmatch(returned_id):
            return "malformed"
        if repo_id and returned_id.casefold() != repo_id.casefold():
            return "identity_mismatch"
        if (
            namespace
            and returned_id.split("/", 1)[0].casefold() != namespace.casefold()
        ):
            return "identity_mismatch"
        if payload.get("private") is True:
            return "private"
        author = payload.get("author")
        if author is not None and (
            not isinstance(author, str)
            or author.casefold() != returned_id.split("/", 1)[0].casefold()
        ):
            return "identity_mismatch"
        return None

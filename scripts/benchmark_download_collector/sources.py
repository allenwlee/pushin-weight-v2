"""Small, bounded readers for the fixed public-data sources."""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import httpx

from core.hf_metadata_client import HFMetadataClient

from .identity import count, day, days, digest, require, timestamp

ARENA_URL = "https://datasets-server.huggingface.co/filter"
ARENA_DATASET = "lmarena-ai/leaderboard-dataset"
ARENA_CONFIG = "text"
ARENA_CONTRACT = "arena-overall-text-v1"
ARENA_LATEST = "https://huggingface.co/datasets/lmarena-ai/leaderboard-dataset/resolve/main/text/latest-00000-of-00001.parquet"
OPENROUTER_URL = "https://openrouter.ai/api/v1/datasets/rankings-daily"
OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
GDPX_URL = "https://gdpx.semianalysis.com/"
PUBLIC_USER_AGENT = "PushinWeight-public-metadata"
SOURCE_URLS = {
    "arena": "https://huggingface.co/datasets/lmarena-ai/leaderboard-dataset",
    "hf": "https://huggingface.co/docs/hub/models-download-stats",
    "openrouter": "https://openrouter.ai/rankings",
    "opencode": "https://opencode.ai/data/llms.txt",
    "gdpx": GDPX_URL,
}


def opencode_url(path):
    require(
        isinstance(path, str)
        and re.fullmatch(
            r"/data/[a-z0-9][a-z0-9_-]{0,80}/[a-z0-9][a-z0-9_-]{0,128}\.json", path
        ),
        "unreviewed OpenCode model endpoint",
    )
    return "https://opencode.ai" + path


def gdpx_url(url):
    """Only the GDPx homepage and its own static build files are fetchable."""
    parsed = urlsplit(url) if isinstance(url, str) else None
    require(
        parsed is not None
        and parsed.scheme == "https"
        and parsed.netloc == "gdpx.semianalysis.com"
        and not parsed.query
        and not parsed.fragment
        and (
            parsed.path == "/"
            or re.fullmatch(r"/_next/static/(?:[A-Za-z0-9_~-][A-Za-z0-9_~.-]*/)*[A-Za-z0-9_~-][A-Za-z0-9_~.-]*\.js", parsed.path)
            and "/." not in parsed.path
        ),
        "untrusted_gdpx_url",
    )
    return url


class SourceError(ValueError):
    """Only fixed, non-secret error codes cross the collection boundary."""


class AmbiguousCatalogMatch(SourceError):
    """More than one native identity satisfies the publisher and model evidence."""


class Budget:
    def __init__(
        self,
        client,
        *,
        max_requests=80,
        max_seconds=180,
        max_bytes=4 * 1024 * 1024,
        cumulative=False,
        clock=time.monotonic,
        sleep=time.sleep,
    ):
        require(
            type(max_requests) is int and max_requests > 0,
            "max_requests must be positive",
        )
        require(
            math.isfinite(max_seconds) and max_seconds > 0,
            "max_seconds must be positive",
        )
        require(type(max_bytes) is int and max_bytes > 0, "max_bytes must be positive")
        self.client, self.clock, self.sleep = client, clock, sleep
        self.remaining = max_requests
        self.deadline = clock() + max_seconds
        self.max_bytes = max_bytes
        self.cumulative = cumulative
        self.opencode_bytes = 0
        self.total_bytes_read = 0
        self.capture = None
        self.collection_scope = None
        self.last_receipt = None

    def public_request(self, url, params=None, *, headers=None):
        """Build independently of client cookies, default credentials and redirects."""
        self.check()
        self.remaining -= 1
        return httpx.Request(
            "GET",
            url,
            params=params,
            headers=headers or {},
            extensions={
                "timeout": httpx.Timeout(
                    min(20, self.deadline - self.clock())
                ).as_dict()
            },
        )

    def response_bytes(self, response, *, cumulative=False, opencode=False):
        content = bytearray()
        for chunk in response.iter_bytes(chunk_size=65536):
            content.extend(chunk)
            self.total_bytes_read += len(chunk)
            if opencode:
                self.opencode_bytes += len(chunk)
            if (
                len(content) > self.max_bytes
                or (cumulative or self.cumulative)
                and self.total_bytes_read > self.max_bytes
                or opencode
                and self.opencode_bytes > self.max_bytes
            ):
                raise SourceError("response_size_cap")
            if self.clock() >= self.deadline:
                raise SourceError("time_cap")
        return bytes(content)

    def check(self):
        if self.remaining <= 0:
            raise SourceError("request_cap")
        if self.clock() >= self.deadline:
            raise SourceError("time_cap")
        if self.cumulative and self.total_bytes_read >= self.max_bytes:
            raise SourceError("byte_cap")

    def get(self, url, params, *, key=None, asset=False, opencode=False, text=False):
        require(not text or not (asset or opencode or key or params), "invalid text request")
        if text:
            gdpx_url(url)
        elif asset:
            parsed = urlsplit(url)
            require(
                parsed.scheme == "https"
                and not parsed.username
                and parsed.port in (None, 443)
                and (
                    parsed.hostname == "huggingface.co"
                    or (parsed.hostname or "").endswith(".hf.co")
                ),
                "untrusted_arena_asset_redirect",
            )
        elif opencode:
            parsed = urlsplit(url)
            require(url == opencode_url(parsed.path), "untrusted_opencode_url")
        else:
            require(
                url in {ARENA_URL, OPENROUTER_URL, OPENROUTER_MODELS_URL},
                "unsupported source URL",
            )
        require(
            not key or url in {OPENROUTER_URL, OPENROUTER_MODELS_URL},
            "credential host mismatch",
        )
        require(not asset or not key, "asset_credentials_forbidden")
        for attempt in range(3):
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            if text:
                headers = {"User-Agent": PUBLIC_USER_AGENT}
            receipt = None
            try:
                # Build independently: do not inherit client cookies/default credentials.
                request = self.public_request(
                    url, None if asset else params, headers=headers
                )
                if self.capture:
                    receipt = self.capture.start(self.collection_scope, str(request.url))
                with closing(
                    self.client.send(
                        request, stream=True, auth=None, follow_redirects=False
                    )
                ) as response:
                    if asset and response.is_redirect:
                        if receipt:
                            self.capture.received(receipt, body=None, status=response.status_code, response_bytes=0)
                        return {"redirect": response.headers.get("location", "")}
                    if response.status_code != 200:
                        if receipt:
                            self.capture.received(receipt, body=None, status=response.status_code, response_bytes=0)
                        code = f"http_{response.status_code}"
                        retry = (
                            response.status_code == 429 or response.status_code >= 500
                        )
                        delay = HFMetadataClient._retry_delay(
                            response.headers.get("retry-after"), 2**attempt
                        )
                    else:
                        content = self.response_bytes(response, opencode=opencode)
                        if receipt:
                            self.capture.received(receipt, body=content, status=200, response_bytes=len(content), media_type=response.headers.get("content-type", "application/octet-stream" if asset else "application/json").split(";")[0])
                        if asset:
                            return bytes(content)
                        if text:
                            self.last_receipt = receipt
                            try:
                                return content.decode("utf-8")
                            except UnicodeDecodeError as exc:
                                raise SourceError("malformed_text") from exc
                        try:
                            payload = json.loads(content)
                        except (ValueError, UnicodeDecodeError) as exc:
                            raise SourceError("malformed_json") from exc
                        if not isinstance(payload, dict):
                            raise SourceError("malformed_payload")
                        return payload
            except httpx.HTTPError:
                if receipt:
                    self.capture.failed(receipt)
                code, retry, delay = "request_error", True, 2**attempt
            except SourceError as exc:
                if receipt:
                    self.capture.failed(receipt, error_code=str(exc))
                raise
            if not retry or attempt == 2:
                raise SourceError(code)
            if self.clock() + delay >= self.deadline or self.remaining <= 0:
                raise SourceError(code)
            self.sleep(delay)
        raise SourceError("request_error")

    def arena_asset(self, config=ARENA_CONFIG, split="latest"):
        require(
            config in {"text", "text_style_control", "agent"}
            and split in {"latest", "full"},
            "unsupported Arena configuration",
        )
        url = f"https://huggingface.co/datasets/{ARENA_DATASET}/resolve/main/{config}/{split}-00000-of-00001.parquet"
        for _ in range(4):
            value = self.get(url, {}, asset=True)
            if isinstance(value, bytes):
                return value
            url = value["redirect"]
        raise SourceError("arena_redirect_cap")

    def hf_counts(self, repo_id, account_kind=None):
        self.check()
        client = HFMetadataClient(
            self.client,
            max_requests=self.remaining,
            max_seconds=self.deadline - self.clock(),
            max_bytes=self.max_bytes,
            max_total_bytes=self.max_bytes - self.total_bytes_read
            if self.cumulative
            else None,
            clock=self.clock,
            sleep=self.sleep,
        )
        client.capture, client.collection_scope = self.capture, self.collection_scope
        try:
            result = (
                client.account_counts(repo_id, account_kind)
                if account_kind
                else client.download_counts(repo_id)
            )
        finally:
            self.remaining -= client.requests
            self.total_bytes_read += client.bytes_received
        if result.outcome != "ok":
            raise SourceError(result.outcome)
        if account_kind:
            count(result.payload.get("numFollowers"))
        elif "downloads" not in result.payload or result.payload["downloads"] is None:
            raise SourceError("hf_downloads_missing")
        else:
            try:
                count(result.payload["downloads"])
            except ValueError as exc:
                raise SourceError("hf_downloads_invalid") from exc
        all_time = result.payload.get("downloadsAllTime")
        if all_time is not None:
            count(all_time)
        return result.payload


def opencode(budget, selected, *, now=None):
    """Capture the entire exposed model history, never index rounding or totals."""
    now = now or datetime.now(UTC)
    require(
        isinstance(selected, list) and 0 < len(selected) <= 100,
        "OpenCode cohort budget",
    )
    identifiers = [item["external_identifier"] for item in selected]
    require(len(set(identifiers)) == len(identifiers), "duplicate OpenCode model")
    for item in selected:
        opencode_url(item["endpoint_path"])
    rows, checks = [], []
    for item in selected:
        identifier, path = item["external_identifier"], item["endpoint_path"]
        check = {"source_identifier": identifier, "endpoint_path": path}
        try:
            payload = budget.get(opencode_url(path), None, opencode=True)
            check.update(body_sha256=digest(payload), native_payload=payload)
            require(
                payload.get("model", {}).get("id") == identifier,
                "OpenCode model identity mismatch",
            )
            revision = timestamp(payload["updatedAt"]).astimezone(UTC)
            require(
                revision <= now.astimezone(UTC) + timedelta(minutes=5),
                "future OpenCode export",
            )
            check["updated_at"] = revision.isoformat()
            daily = payload["usage"]["daily"]
            require(
                isinstance(daily, list) and 0 < len(daily) <= 366,
                "OpenCode history row budget",
            )
            own, seen = [], set()
            for native in daily:
                label = day(native["date"])
                require(
                    label <= revision.date() and label not in seen,
                    "future or duplicate OpenCode date",
                )
                seen.add(label)
                require("tokens" in native, "missing OpenCode tokens")
                for key in ("tokens", "uniqueUsers", "sessions"):
                    if key in native:
                        require(
                            type(native[key]) is int and 0 <= native[key] < 10**30,
                            "invalid OpenCode count",
                        )
                own.append(
                    {
                        **native,
                        "model_id": identifier,
                        "_source_metadata": {
                            "endpoint_path": path,
                            "updated_at": revision.isoformat(),
                            "endpoint_body_sha256": check["body_sha256"],
                            "period_status": "partial"
                            if label == revision.date()
                            else "completed",
                            "traffic_scope": "opencode_go_and_free",
                            "approximate_metrics": ["unique_users", "sessions"],
                        },
                    }
                )
            rows.extend(own)
            checks.append(
                {**check, "status": "ok", "dates": sorted(d.isoformat() for d in seen)}
            )
        except (ValueError, TypeError, KeyError) as exc:
            check.update(status="error", error_code=safe_error(exc))
            checks.append(check)
            rows.append(
                {
                    "model_id": identifier,
                    "status": "error",
                    "_source_metadata": {"endpoint_path": path},
                }
            )
    return {
        "status": "ok" if all(c["status"] == "ok" for c in checks) else "partial",
        "rows": rows,
        "endpoint_checks": checks,
        "coverage": "entire_exposed_model_history",
    }


def gdpx(budget, *, previous_probe=None, today=None):
    """Read the whole published GDPx dataset, or raise a typed ``GdpxError``.

    Fetches the homepage and every same-host JavaScript chunk it references,
    selects exactly one embedded dataset, validates it and checks recomputed
    headline scores against the server-rendered leaderboard.
    """
    from core import benchmark_gdpx as parse

    requests = []

    def fetch(url):
        try:
            body = budget.get(url, None, text=True)
        except SourceError as exc:
            code = str(exc)
            challenged = code in {"http_403", "http_429"}
            raise parse.GdpxError(
                "fetch_challenged" if challenged else "fetch_failed",
                code,
                requests=requests,
            ) from exc
        raw = body.encode("utf-8")
        requests.append(
            {
                "url": url,
                "bytes": len(raw),
                "body_sha256": hashlib.sha256(raw).hexdigest(),
                "request_id": getattr(budget.last_receipt, "pk", None),
            }
        )
        return body

    try:
        page = fetch(GDPX_URL)
        paths, refused = parse.chunk_references(page)
        if not paths:
            raise parse.GdpxError("fetch_challenged", "no_chunk_references")
        chunks = {path: fetch(gdpx_url(GDPX_URL.rstrip("/") + path)) for path in paths}
        dataset, partners, chunk = parse.select_dataset(chunks)
        parse.validate_dataset(dataset, partners, today=today)
        headline_check = parse.check_headlines(dataset, partners, page)
    except parse.GdpxError as exc:
        exc.requests = requests
        raise
    probe = parse.version_probe(page, dataset)
    return {
        "status": "ok",
        "source_url": GDPX_URL,
        "updated_at": dataset["updatedAt"],
        "dataset": dataset,
        "partners": partners,
        "dataset_sha256": parse.canonical_digest(dataset),
        "dataset_chunk": chunk,
        "expected_observation_count": parse.expected_observation_count(dataset),
        "headline_check": headline_check,
        "version_probe": probe,
        "anomalies": parse.probe_anomalies(probe, previous_probe),
        "requests": requests,
        "refused_references": refused,
        "coverage": "full_published_dataset",
    }


def validate_arena_row(row, start_date, end_date, *, config="text"):
    agent = config == "agent"
    require(isinstance(row, dict), "arena_invalid_row")
    model, published = row.get("model_name"), row.get("leaderboard_publish_date")
    require(isinstance(model, str) and 0 < len(model) <= 256, "arena_invalid_model")
    require(
        row.get("category") == "overall"
        and day(start_date) <= day(published) <= day(end_date),
        "arena_scope_mismatch",
    )
    score = "score" if agent else "rating"
    lower = "score_ci_lower" if agent else "rating_lower"
    upper = "score_ci_upper" if agent else "rating_upper"
    require(score in row, "arena_missing_score")
    for field in (score, lower, upper):
        value = row.get(field)
        if value is None and field != score:
            continue
        require(
            type(value) in (int, float) and math.isfinite(value), "arena_invalid_rating"
        )
    require(
        row.get(lower) is None or row[lower] <= row[score], "arena_invalid_interval"
    )
    require(
        row.get(upper) is None or row[score] <= row[upper], "arena_invalid_interval"
    )
    for field in ("observation_count", "session_count") if agent else ("vote_count",):
        votes = row.get(field)
        if votes is None:
            continue
        require(
            type(votes) in (int, float)
            and math.isfinite(votes)
            and votes >= 0
            and int(votes) == votes,
            "arena_invalid_count",
        )
    return published, model


def arena_latest(budget, *, config=ARENA_CONFIG):
    """The official latest artifact avoids the Dataset Viewer's cold search index."""
    return read_arena_latest(lambda: budget.arena_asset(config=config), config=config)


def read_arena_latest(load_content, *, config=ARENA_CONFIG):
    """Validate a current publication, including when its bytes are shared by release lookups."""
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as exc:
        raise SourceError("install_benchmark_extra_for_arena") from exc
    content = load_content()
    try:
        parquet = pq.ParquetFile(
            pa.BufferReader(content),
            arrow_extensions_enabled=False,
            thrift_string_size_limit=1024 * 1024,
            thrift_container_size_limit=100000,
        )
        require(parquet.metadata.num_rows <= 50000, "arena_row_cap")
        require(
            sum(
                parquet.metadata.row_group(i).total_byte_size
                for i in range(parquet.metadata.num_row_groups)
            )
            <= 32 * 1024 * 1024,
            "arena_decoded_size_cap",
        )
        fields = {
            "model_name",
            "category",
            "leaderboard_publish_date",
            "score" if config == "agent" else "rating",
        }
        require(fields <= set(parquet.schema.names), "arena_schema_changed")
        rows = [r for r in parquet.read().to_pylist() if r["category"] == "overall"]
    except pa.ArrowException as exc:
        raise SourceError("arena_invalid_parquet") from exc
    require(bool(rows), "arena_missing_overall")
    seen = set()
    for row in rows:
        identity = validate_arena_row(
            row, "2023-01-01", datetime.now(UTC).date().isoformat(), config=config
        )
        require(identity not in seen, "arena_duplicate_model")
        seen.add(identity)
    require(
        len({r["leaderboard_publish_date"] for r in rows}) == 1,
        "arena_latest_has_multiple_publications",
    )
    published = rows[0]["leaderboard_publish_date"]
    return {
        "status": "ok",
        "rows": rows,
        "config": config,
        "score_contract": f"arena-overall-{config}-v1",
        "as_of": published,
        "coverage": "latest_publication_only",
        "artifact_url": f"https://huggingface.co/datasets/{ARENA_DATASET}/resolve/main/{config}/latest-00000-of-00001.parquet",
        "artifact_sha256": hashlib.sha256(content).hexdigest(),
        "start_date": published,
        "end_date": published,
    }


def arena(
    budget,
    start_date,
    end_date,
    *,
    max_pages=50,
    history=False,
    config=ARENA_CONFIG,
    carry_in_days=30,
):
    """Read complete publications, including at most 30 days of carry-in history."""
    require(type(max_pages) is int and max_pages > 0, "max_pages must be positive")
    days(start_date, end_date)
    require(
        config in {"text", "text_style_control", "agent"},
        "unsupported Arena configuration",
    )
    if not history:
        return arena_latest(budget, config=config)
    require(
        type(carry_in_days) is int and 0 <= carry_in_days <= 30,
        "invalid Arena carry-in",
    )
    start = (day(start_date) - timedelta(days=carry_in_days)).isoformat()
    where = f"\"category\"='overall' AND \"leaderboard_publish_date\">='{start}' AND \"leaderboard_publish_date\"<='{end_date}'"
    rows, total, revision = [], None, None
    seen = set()
    for page in range(max_pages):
        payload = budget.get(
            ARENA_URL,
            {
                "dataset": ARENA_DATASET,
                "config": config,
                "split": "full",
                "where": where,
                "offset": len(rows),
                "length": 100,
            },
        )
        current_total = count(payload.get("num_rows_total"))
        current_revision = payload.get("dataset_git_revision")
        require(payload.get("partial") is not True, "arena_partial_index")
        if total is None:
            total, revision = current_total, current_revision
        require(
            total == current_total and revision == current_revision,
            "arena_changed_during_pagination",
        )
        batch = payload.get("rows")
        require(isinstance(batch, list) and len(batch) <= 100, "arena_invalid_page")
        require(bool(batch) or total == 0, "arena_incomplete_page")
        for item in batch:
            require(
                isinstance(item, dict) and not item.get("truncated_cells"),
                "arena_truncated_row",
            )
            row = item.get("row")
            identity = validate_arena_row(row, start, end_date, config=config)
            require(identity not in seen, "arena_duplicate_model")
            seen.add(identity)
            rows.append(row)
        require(len(rows) <= total, "arena_invalid_total")
        if len(rows) == total:
            return {
                "status": "ok",
                "rows": rows,
                "revision": revision,
                "config": config,
                "score_contract": f"arena-overall-{config}-v1",
                "start_date": start,
                "end_date": end_date,
                "as_of": max(
                    (r["leaderboard_publish_date"] for r in rows), default=None
                ),
                "coverage": "publication_window",
            }
    raise SourceError("arena_page_cap")


def hf(budget, products):
    rows = []
    for product in products:
        row = {
            "product_key": product["product_key"],
            **(
                {
                    "account_identifier": product["account_identifier"],
                    "account_kind": product["account_kind"],
                }
                if "account_identifier" in product
                else {"repo_id": product["repo_id"]}
            ),
            "observed_at": datetime.now(UTC).isoformat(),
        }
        try:
            row.update(
                status="ok",
                raw=(
                    budget.hf_counts(
                        product["account_identifier"], product["account_kind"]
                    )
                    if "account_identifier" in product
                    else budget.hf_counts(product["repo_id"])
                ),
            )
        except (ValueError, TypeError, KeyError) as exc:
            row.update(status="error", error=safe_error(exc))
        row["observed_at"] = datetime.now(UTC).isoformat()
        rows.append(row)
    return {
        "status": "ok"
        if rows and all(r["status"] == "ok" for r in rows)
        else "partial"
        if rows
        else "not_configured",
        "rows": rows,
    }


def openrouter(budget, start_date, end_date, *, key, today=None):
    window = set(days(start_date, end_date))
    require(day(start_date) >= day("2025-01-01"), "openrouter_history_floor")
    require(
        day(end_date) < (today or datetime.now(UTC).date()),
        "openrouter_requires_completed_utc_days",
    )
    if not key:
        raise SourceError("missing_openrouter_key")
    payload = budget.get(
        OPENROUTER_URL,
        {"start_date": start_date, "end_date": end_date, "period": "day"},
        key=key,
    )
    meta, rows = payload.get("meta"), payload.get("data")
    require(
        isinstance(meta, dict) and meta.get("version") == "v1",
        "openrouter_unknown_version",
    )
    require(
        meta.get("start_date") == start_date and meta.get("end_date") == end_date,
        "openrouter_scope_mismatch",
    )
    timestamp(meta.get("as_of"))
    require(isinstance(rows, list), "openrouter_invalid_rows")
    seen, day_counts, other = set(), {}, set()
    for row in rows:
        require(
            isinstance(row, dict) and row.get("date") in window,
            "openrouter_invalid_date",
        )
        model, tokens = row.get("model_permaslug"), row.get("total_tokens")
        require(
            isinstance(model, str)
            and 0 < len(model) <= 256
            and (model == "other" or "/" in model),
            "openrouter_invalid_model",
        )
        require(
            isinstance(tokens, str)
            and tokens.isascii()
            and tokens.isdecimal()
            and len(tokens) <= 30,
            "openrouter_invalid_tokens",
        )
        identity = row["date"], model
        require(identity not in seen, "openrouter_duplicate_model")
        seen.add(identity)
        day_counts[row["date"]] = day_counts.get(row["date"], 0) + 1
        if model == "other":
            other.add(row["date"])
    require(
        all(n - int(day in other) <= 50 for day, n in day_counts.items()),
        "openrouter_unexpected_population",
    )
    # Empty/missing dates are retained as missing data, never filled with zero.
    return {
        "status": "ok",
        "rows": rows,
        "meta": meta,
        "as_of": meta["as_of"],
        "missing_dates": sorted(window - day_counts.keys()),
        "coverage": "top_50_public_models",
    }


def openrouter_catalog_page(budget, *, key, offset=0, limit=500, authors=None):
    """Native catalog IDs and creation clocks; no inference of usage identities."""
    require(isinstance(key, str) and key, "OpenRouter project credential required")
    require(type(offset) is int and 0 <= offset <= 1000000, "invalid catalog offset")
    require(type(limit) is int and 1 <= limit <= 1000, "invalid catalog page limit")
    params = {"offset": offset, "limit": limit}
    if authors:
        require(
            isinstance(authors, list)
            and all(
                isinstance(a, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", a)
                for a in authors
            ),
            "reviewed author slugs required",
        )
        params["model_authors"] = ",".join(authors)
    before = budget.remaining
    payload = budget.get(OPENROUTER_MODELS_URL, params, key=key)
    rows = payload.get("data")
    require(
        isinstance(rows, list) and len(rows) <= limit, "bounded model catalog required"
    )
    seen = set()
    for row in rows:
        require(
            isinstance(row, dict)
            and isinstance(row.get("id"), str)
            and 0 < len(row["id"]) <= 256
            and row["id"] not in seen
            and isinstance(row.get("canonical_slug"), str)
            and (
                row.get("created") is None
                or type(row["created"]) is int
                and row["created"] >= 0
            ),
            "invalid native catalog model",
        )
        seen.add(row["id"])
    next_link = payload.get("links", {}).get("next")
    total = payload.get("total_count")
    require(
        total is None or type(total) is int and total >= offset + len(rows),
        "invalid catalog total",
    )
    next_offset = None
    if next_link:
        parsed = urlsplit(next_link)
        require(
            parsed.scheme == "https"
            and parsed.hostname == "openrouter.ai"
            and parsed.path == "/api/v1/models"
            and parsed.port in (None, 443)
            and not parsed.username
            and not parsed.password
            and not parsed.fragment,
            "untrusted catalog pagination",
        )
        from urllib.parse import parse_qs

        query = parse_qs(parsed.query, strict_parsing=True)
        require(
            set(query) <= {"offset", "limit", "model_authors"}
            and len(query.get("offset", [])) == 1
            and query["offset"][0].isdigit(),
            "invalid catalog continuation",
        )
        next_offset = int(query["offset"][0])
        require(
            next_offset > offset and next_offset <= 1000000, "catalog pagination loop"
        )
    elif total is not None and offset + len(rows) < total:
        require(bool(rows), "catalog incomplete empty page")
        next_offset = offset + len(rows)
    elif total is None and len(rows) == limit:
        next_offset = offset + len(rows)
    return {
        "rows": rows,
        "complete": next_offset is None,
        "next_offset": next_offset,
        "total_count": total,
        "observed_at": datetime.now(UTC).isoformat(),
        "request_count": before - budget.remaining,
        "source_url": OPENROUTER_MODELS_URL,
        "request_params": params,
        "catalog_ids_are_usage_ids": False,
    }


def safe_error(exc):
    # Never persist an HTTP response body, key, URL query, or exception repr.
    if isinstance(exc, SourceError):
        return str(exc)
    return "invalid_source_data"

from __future__ import annotations

import json

import pytest

from scripts.staging_refresh.receipt import (
    Receipt,
    ReceiptError,
    decode_database_comment,
    encode_database_comment,
)


def _payload() -> dict[str, object]:
    return {
        "version": 1,
        "action": "refresh",
        "completed_at": "2026-08-27T01:02:03+00:00",
        "source_resource_id": "dpg-production-a",
        "source_database": "pushinweight_shadow",
        "target_resource_id": "dpg-staging-a",
        "canonical_database": "pushinweight_staging",
        "recovery_database": "pushinweight_staging_recovery_20260827t010203z",
        "snapshot_at": "2026-08-27T01:00:00+00:00",
        "dump_checksum": "a" * 64,
        "dump_bytes": 1234,
        "source_counts": {"posts": 12, "brands": 2},
        "candidate_counts": {"posts": 12, "brands": 2},
        "translation_counts": {"posts.text_en": 11, "brands": 2},
        "classification_counts": {"posts_brands": 8},
        "scrubbed_rows": {"auth_user": 1, "django_session": 4},
        "latest_timestamps": {"posts.created_at": "2026-08-27T01:00:00+00:00"},
        "terminal_narrative_count": 3,
        "current_narrative_count": 2,
        "rollback_confirmation": (
            "ROLLBACK staging/pushinweight_staging_recovery_20260827t010203z "
            "-> staging/pushinweight_staging"
        ),
    }


def test_receipt_round_trips_through_both_database_comments() -> None:
    receipt = Receipt.from_payload(_payload())
    active = encode_database_comment(
        marker_prefix="staging-refresh/v1",
        state="active",
        database="pushinweight_staging",
        receipt=receipt,
    )
    recovery = encode_database_comment(
        marker_prefix="staging-refresh/v1",
        state="recovery",
        database=receipt.recovery_database,
        receipt=receipt,
    )

    active_record = decode_database_comment(active, marker_prefix="staging-refresh/v1")
    recovery_record = decode_database_comment(
        recovery, marker_prefix="staging-refresh/v1"
    )

    assert active_record.state == "active"
    assert recovery_record.state == "recovery"
    assert active_record.receipt == recovery_record.receipt == receipt
    assert json.loads(receipt.to_json())["dump_checksum"] == "a" * 64


@pytest.mark.parametrize(
    "mutation",
    [
        {"password": "do-not-serialize"},
        {"environment": {"DATABASE_URL": "hidden"}},
        {"source_database": "postgresql://reader:test@source/database"},
        {"dump_checksum": "not-a-checksum"},
        {"translation_counts": {"posts.text_en": -1}},
        {"current_narrative_count": True},
        {
            "rollback_confirmation": (
                "ROLLBACK staging/pushinweight_staging_recovery_20260826t010203z "
                "-> staging/pushinweight_staging"
            )
        },
    ],
)
def test_receipt_rejects_unknown_or_secret_shaped_fields(
    mutation: dict[str, object],
) -> None:
    payload = {**_payload(), **mutation}

    with pytest.raises(ReceiptError):
        Receipt.from_payload(payload)


def test_comment_rejects_unknown_state_database_or_payload_fields() -> None:
    receipt = Receipt.from_payload(_payload())

    with pytest.raises(ReceiptError, match="comment_state_invalid"):
        encode_database_comment(
            marker_prefix="staging-refresh/v1",
            state="building",
            database="pushinweight_staging",
            receipt=receipt,
        )

    raw = json.loads(
        encode_database_comment(
            marker_prefix="staging-refresh/v1",
            state="active",
            database="pushinweight_staging",
            receipt=receipt,
        ).removeprefix("staging-refresh/v1:")
    )
    raw["url"] = "postgresql://reader:test@source/database"
    tampered = "staging-refresh/v1:" + json.dumps(raw)

    with pytest.raises(ReceiptError, match="comment_unknown_fields"):
        decode_database_comment(tampered, marker_prefix="staging-refresh/v1")


def test_receipt_round_trips_windowed_fields_and_preserves_legacy_v1_compat() -> None:
    legacy = Receipt.from_payload(_payload())
    assert legacy.window_days is None
    assert legacy.window_cutoff is None
    assert "window_days" not in legacy.to_payload()
    assert "window_cutoff" not in legacy.to_payload()

    windowed_payload = {
        **_payload(),
        "window_days": 30,
        "window_cutoff": "2026-07-28T01:00:00+00:00",
    }
    windowed = Receipt.from_payload(windowed_payload)
    assert windowed.window_days == 30
    assert windowed.window_cutoff == "2026-07-28T01:00:00+00:00"
    encoded = encode_database_comment(
        marker_prefix="staging-refresh/v1",
        state="active",
        database="pushinweight_staging",
        receipt=windowed,
    )
    decoded = decode_database_comment(encoded, marker_prefix="staging-refresh/v1")
    assert decoded.receipt == windowed
    assert decoded.receipt.window_days == 30
    assert decoded.receipt.window_cutoff == "2026-07-28T01:00:00+00:00"


@pytest.mark.parametrize(
    "mutation",
    [
        {"window_days": 30},
        {"window_cutoff": "2026-07-28T01:00:00+00:00"},
        {"window_days": 0, "window_cutoff": "2026-07-28T01:00:00+00:00"},
        {"window_days": True, "window_cutoff": "2026-07-28T01:00:00+00:00"},
        {"window_days": 30, "window_cutoff": "2026-07-28T01:00:00"},
    ],
)
def test_receipt_rejects_invalid_window_fields(mutation: dict[str, object]) -> None:
    payload = {**_payload(), **mutation}
    with pytest.raises(ReceiptError):
        Receipt.from_payload(payload)


def test_receipt_accepts_catalog_and_runtime_intent_scrubbed_row_keys() -> None:
    payload = {
        **_payload(),
        "scrubbed_rows": {
            "auth_user": 1,
            "collection_observations:catalog": 0,
            "collection_runs:content": 0,
            "collection_jobs:runtime_intent": 0,
        },
    }
    receipt = Receipt.from_payload(payload)
    assert receipt.scrubbed_rows["collection_observations:catalog"] == 0
    assert receipt.scrubbed_rows["collection_jobs:runtime_intent"] == 0

    bad = {**_payload(), "scrubbed_rows": {"bad:key:extra": 1}}
    with pytest.raises(ReceiptError, match="receipt_field_invalid:scrubbed_rows"):
        Receipt.from_payload(bad)

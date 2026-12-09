"""Idempotent Deploy 1 backfill of legacy product alias pockets into product_aliases.

Copies non-duplicate provider slugs from ``source_subject_mappings.identifier_metadata['aliases']``
and any historical ``event_dossier_claims`` rows with ``extraction_version='pulse-release-alias-v1'``
into ``product_aliases`` / ``product_alias_evidence`` while leaving the legacy pockets intact
during Deploy 1 rolling overlap. Never creates stub Product rows.
"""

from __future__ import annotations

import json
import re
from typing import ClassVar

from django.db import migrations

BACKFILL_POLICY_VERSION = "backfill-0253-v1"
RELEASE_ALIAS_VERSION = "pulse-release-alias-v1"
_WS_STRIP = " \t\r\n\f\v\u00a0\u3000"


def _normalize_name_alias(value: str) -> str:
    trimmed = value.strip(_WS_STRIP)
    if not trimmed:
        return ""
    return re.sub(r"[\s\u00a0\u3000_-]+", "-", trimmed).casefold()


_BACKFILL_PROVIDER_SLUGS_SQL = r"""
WITH raw_candidates AS (
    SELECT
        p.id AS product_id,
        ssm.id AS source_subject_mapping_id,
        ssm.source_id AS source_id,
        ssm.subject_id AS subject_id,
        p.repo_id AS product_repo_id,
        btrim((elem #>> '{}')::text COLLATE "default", E' \t\r\n\f\v\u00a0\u3000') AS raw_alias,
        lower(
            btrim((elem #>> '{}')::text COLLATE "default", E' \t\r\n\f\v\u00a0\u3000')
        ) COLLATE "C" AS normalized_alias
    FROM source_subject_mappings ssm
    JOIN measurement_subjects ms ON ms.id = ssm.subject_id
    JOIN products p ON p.product_key = ms.product_key
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE
            WHEN jsonb_typeof(ssm.identifier_metadata->'aliases') = 'array'
            THEN ssm.identifier_metadata->'aliases'
            ELSE '[]'::jsonb
        END
    ) AS elem
    WHERE ssm.purpose = 'catalog'
      AND ms.subject_kind = 'product'
      AND ssm.identifier_metadata ? 'aliases'
      AND jsonb_typeof(elem) = 'string'
),
filtered AS (
    SELECT DISTINCT ON (rc.product_id, rc.source_subject_mapping_id, rc.normalized_alias)
        rc.product_id,
        rc.raw_alias,
        rc.normalized_alias,
        rc.source_id,
        rc.source_subject_mapping_id
    FROM raw_candidates rc
    WHERE rc.raw_alias <> ''
      AND rc.normalized_alias <> ''
      AND char_length(rc.normalized_alias) <= 256
      AND NOT EXISTS (
          SELECT 1
          FROM source_subject_mappings sib
          WHERE sib.subject_id = rc.subject_id
            AND sib.source_id = rc.source_id
            AND sib.purpose = 'catalog'
            AND lower(
                btrim(sib.normalized_identifier::text COLLATE "default", E' \t\r\n\f\v\u00a0\u3000')
            ) COLLATE "C" = rc.normalized_alias
      )
      AND NOT (
          rc.source_id = 'hf'
          AND rc.product_repo_id IS NOT NULL
          AND lower(
              btrim(rc.product_repo_id::text COLLATE "default", E' \t\r\n\f\v\u00a0\u3000')
          ) COLLATE "C" = rc.normalized_alias
      )
    ORDER BY rc.product_id, rc.source_subject_mapping_id, rc.normalized_alias, rc.raw_alias
)
INSERT INTO product_aliases (
    product_id,
    alias,
    normalized_alias,
    alias_kind,
    trust_status,
    scoped_brand_id,
    source_id,
    source_subject_mapping_id,
    policy_version,
    reviewed_by,
    reviewed_at,
    review_reason,
    created_at,
    updated_at
)
SELECT
    f.product_id,
    f.raw_alias,
    f.normalized_alias,
    'provider_slug',
    'confirmed',
    NULL,
    f.source_id,
    f.source_subject_mapping_id,
    %s,
    '',
    NULL,
    '',
    NOW(),
    NOW()
FROM filtered f
ON CONFLICT (product_id, source_subject_mapping_id, normalized_alias)
WHERE source_subject_mapping_id IS NOT NULL
DO NOTHING;
"""


def _extract_release_claim_names(archive_body, assertion_text: str) -> list[str]:
    names: list[str] = []
    if archive_body is not None:
        try:
            packet = json.loads(bytes(archive_body).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
            packet = None
        finding = packet.get("finding") if isinstance(packet, dict) else None
        if isinstance(finding, dict):
            observed = finding.get("observed_name")
            if isinstance(observed, str) and observed.strip(_WS_STRIP):
                names.append(observed.strip(_WS_STRIP))
            alias_ev = finding.get("alias_evidence")
            if isinstance(alias_ev, dict):
                alternate = alias_ev.get("observed_name")
                if isinstance(alternate, str) and alternate.strip(_WS_STRIP):
                    names.append(alternate.strip(_WS_STRIP))
    if not names and isinstance(assertion_text, str) and assertion_text.strip(_WS_STRIP):
        names.append(assertion_text.strip(_WS_STRIP))
    return names


def backfill_product_aliases_db(
    db_connection,
    *,
    policy_version: str = BACKFILL_POLICY_VERSION,
) -> dict[str, int]:
    """Idempotently backfill both legacy alias pockets on ``db_connection``."""
    with db_connection.cursor() as cursor:
        cursor.execute("SET LOCAL lock_timeout = '5s'")
        cursor.execute(_BACKFILL_PROVIDER_SLUGS_SQL, [policy_version])
        provider_inserted = max(cursor.rowcount, 0)

        prefix = f"{RELEASE_ALIAS_VERSION}:"
        cursor.execute(
            """
            SELECT
                edc.id,
                edc.assertion_text,
                edc.recorded_at,
                p.id,
                p.display_name,
                eds.post_id,
                po.author_account_key,
                po.is_retweet,
                po.is_quote,
                po.quoted_status_id,
                po.conversation_id,
                po.in_reply_to_id,
                cea.body,
                anc_match.id
            FROM event_dossier_claims edc
            JOIN products p ON p.id = edc.reported_product_id
            JOIN event_dossier_sources eds ON eds.id = edc.event_dossier_source_id
            LEFT JOIN posts po ON po.tweet_id = eds.post_id
            LEFT JOIN collection_evidence_archives cea ON cea.id = edc.source_archive_id
            LEFT JOIN LATERAL (
                SELECT anc.id
                FROM event_dossier_claims anc
                WHERE edc.source_archive_id IS NOT NULL
                  AND starts_with(edc.scope_key, %s)
                  AND anc.event_dossier_source_id = edc.event_dossier_source_id
                  AND anc.source_archive_id = edc.source_archive_id
                  AND anc.scope_key = 'pulse-finding-v1:' || substr(edc.scope_key, %s)
                ORDER BY anc.recorded_at DESC, anc.id DESC
                LIMIT 1
            ) anc_match ON TRUE
            WHERE edc.extraction_version = %s
            ORDER BY edc.recorded_at, edc.id
            """,
            [prefix, len(prefix) + 1, RELEASE_ALIAS_VERSION],
        )
        claim_rows = cursor.fetchall()

        release_inserted = 0
        evidence_inserted = 0
        for (
            claim_id,
            assertion_text,
            recorded_at,
            product_id,
            display_name,
            post_id,
            author_account_key,
            is_retweet,
            is_quote,
            quoted_status_id,
            conversation_id,
            in_reply_to_id,
            archive_body,
            anchor_claim_id,
        ) in claim_rows:
            canonical_key = _normalize_name_alias(display_name) if isinstance(display_name, str) else ""
            candidate_names = _extract_release_claim_names(archive_body, assertion_text or "")
            seen_norm: set[str] = set()
            for raw_name in candidate_names:
                norm_key = _normalize_name_alias(raw_name)
                if not norm_key or len(norm_key) > 256 or norm_key == canonical_key or norm_key in seen_norm:
                    continue
                seen_norm.add(norm_key)
                cursor.execute(
                    """
                    INSERT INTO product_aliases (
                        product_id,
                        alias,
                        normalized_alias,
                        alias_kind,
                        trust_status,
                        scoped_brand_id,
                        source_id,
                        source_subject_mapping_id,
                        policy_version,
                        reviewed_by,
                        reviewed_at,
                        review_reason,
                        created_at,
                        updated_at
                    )
                    VALUES (
                        %s, %s, %s, 'release_claim', 'confirmed',
                        NULL, NULL, NULL, %s, '', NULL, '', NOW(), NOW()
                    )
                    ON CONFLICT (product_id, normalized_alias)
                    WHERE source_subject_mapping_id IS NULL
                    DO UPDATE SET
                        alias = CASE
                            WHEN product_aliases.alias_kind = 'runtime_observed'
                            THEN EXCLUDED.alias
                            ELSE product_aliases.alias
                        END,
                        alias_kind = CASE
                            WHEN product_aliases.alias_kind = 'runtime_observed'
                            THEN 'release_claim'
                            ELSE product_aliases.alias_kind
                        END,
                        trust_status = 'confirmed',
                        scoped_brand_id = CASE
                            WHEN product_aliases.alias_kind = 'runtime_observed'
                            THEN NULL
                            ELSE product_aliases.scoped_brand_id
                        END,
                        policy_version = CASE
                            WHEN product_aliases.alias_kind = 'runtime_observed'
                            THEN EXCLUDED.policy_version
                            ELSE product_aliases.policy_version
                        END,
                        updated_at = NOW()
                    WHERE product_aliases.trust_status <> 'rejected'
                    RETURNING id, (xmax = 0) AS inserted
                    """,
                    [product_id, raw_name, norm_key, policy_version],
                )
                upsert_row = cursor.fetchone()
                if upsert_row is None:
                    # Terminal rejected row: leave untouched and never attach new evidence.
                    continue
                alias_id, was_inserted = upsert_row
                if was_inserted:
                    release_inserted += 1
                effective_author = None if is_retweet else author_account_key
                if post_id is None or (is_quote and not quoted_status_id):
                    root_post_id = ""
                else:
                    root_post_id = quoted_status_id or conversation_id or in_reply_to_id or post_id
                cursor.execute(
                    """
                    INSERT INTO product_alias_evidence (
                        product_alias_id,
                        source_post_id,
                        source_claim_id,
                        author_account_key,
                        root_post_id,
                        observed_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT DO NOTHING
                    """,
                    [
                        alias_id,
                        post_id,
                        anchor_claim_id or claim_id,
                        effective_author,
                        root_post_id,
                        recorded_at,
                    ],
                )
                if cursor.rowcount > 0:
                    evidence_inserted += cursor.rowcount

    return {
        "provider_slug_inserted": provider_inserted,
        "release_claim_inserted": release_inserted,
        "evidence_inserted": evidence_inserted,
    }


def forwards(apps, schema_editor):
    backfill_product_aliases_db(schema_editor.connection)


class Migration(migrations.Migration):

    dependencies: ClassVar[list] = [
        ("core", "0252_product_aliases_schema"),
    ]

    operations: ClassVar[list] = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]

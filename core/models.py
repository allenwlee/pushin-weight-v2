"""Django models for x-monitor v2.

This is the single source of truth for the DB schema. Migrations are
auto-generated from these via `python manage.py makemigrations core`.

Mirrors the live SQLite schema at x-monitoring/data/x_monitoring.db
(v39, 31 tables), migrated to Django ORM with pushin_weight conventions.

Conventions:
- Entity and lookup tables use their natural key as the PK
  (TEXT for slugs, handles, tweet_ids, keys). No synthetic id.
- Junction and i18n-label tables use CompositePrimaryKey (import from
  `django.db.models`). No surrogate id column.
- Only control-plane tables (products, search_queries) keep
  BigAutoField synthetic id.
- All timestamps are DateTimeField (TIMESTAMPTZ with USE_TZ=True).
- Natural keys (slugs, handles, namespaces) use VARCHAR(64) with
  db_collation="case_insensitive" for case-insensitive equality.
- Enum families (post_type, sentiment, discourse, nationalism, role)
  are lookup tables, not PG ENUMs — separate *_keys and *_labels
  tables.
- For FK columns that reference a natural-key PK, use to_field and
  db_column to match the existing SQLite column names.
- Use class Meta: db_table = "..." to match existing table names
  exactly.
- No soft-delete columns.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, ClassVar, Literal
from urllib.parse import urlparse

from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import GinIndex, GistIndex, OpClass
from django.db import IntegrityError, models, router, transaction
from django.db.models.functions import MD5, Coalesce, Collate, Upper
from django.db.models.lookups import Exact, IsNull, LessThanOrEqual
from django.utils import timezone

from core.measurement_time import measurement_window


class Actor(models.Model):
    """Stable internal performer identity, independent of login accounts."""

    class Kind(models.TextChoices):
        HUMAN = "human", "Human"
        AGENT = "agent", "Agent"
        SYSTEM = "system", "System"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    actor_kind = models.CharField(max_length=16, choices=Kind.choices)
    actor_key = models.CharField(max_length=128)

    class Meta:
        db_table = "actors"
        constraints: ClassVar[list] = [
            models.UniqueConstraint(
                fields=["actor_kind", "actor_key"], name="uq_actor_kind_key"
            ),
            models.CheckConstraint(
                condition=models.Q(actor_kind__in=["human", "agent", "system"]),
                name="ck_actor_kind",
            ),
            models.CheckConstraint(
                condition=~models.Q(actor_key__regex=r"^[[:space:]]|[[:space:]]$|^$"),
                name="ck_actor_key",
            ),
        ]


class TimeZone(models.Model):
    """Shared IANA zone/link identity; never an inferred current UTC offset."""

    code = models.CharField(max_length=64, primary_key=True)

    class Meta:
        db_table = "time_zones"
        constraints: ClassVar[list] = [
            models.CheckConstraint(
                condition=models.Q(
                    code__regex=r"^[A-Za-z0-9._+-]+(/[A-Za-z0-9._+-]+)*$"
                ),
                name="ck_time_zone_code_grammar",
            ),
        ]


class Language(models.Model):
    """One registered canonical primary-language subtag, including explicit und."""

    code = models.CharField(max_length=8, primary_key=True)

    class Meta:
        db_table = "languages"
        constraints: ClassVar[list] = [
            models.CheckConstraint(
                condition=models.Q(code__regex=r"^[a-z]{2,8}$"),
                name="ck_language_code_grammar",
            ),
        ]


class Locale(models.Model):
    """A full language tag; source zh-CN and the app's zh-Hans stay distinct."""

    code = models.CharField(max_length=255, primary_key=True)
    language = models.ForeignKey(
        Language, on_delete=models.PROTECT, related_name="locales"
    )

    class Meta:
        db_table = "locales"
        constraints: ClassVar[list] = [
            models.UniqueConstraint(
                models.functions.Lower("code"), name="uq_locale_code_casefold"
            ),
            models.CheckConstraint(
                condition=models.Q(code__regex=r"^[a-z]{2,8}(-[A-Za-z0-9]{1,8})*$"),
                name="ck_locale_code_grammar",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    language_id=models.Func(
                        models.functions.Lower("code"),
                        models.Value("-"),
                        models.Value(1),
                        function="split_part",
                        output_field=models.CharField(),
                    ),
                ),
                name="ck_locale_primary_language",
            ),
        ]


class MeasurementUnit(models.Model):
    """Immutable unit identity; a shared code does not imply scale conversion."""

    code = models.CharField(max_length=64, primary_key=True)

    class Meta:
        db_table = "measurement_units"
        constraints: ClassVar[list] = [
            models.CheckConstraint(
                condition=models.Q(code__regex=r"^[a-z][a-z0-9_]*$"),
                name="ck_measurement_unit_code_grammar",
            ),
        ]


class Currency(models.Model):
    """Registered ISO 4217 identity, including historical currency codes."""

    code = models.CharField(max_length=3, primary_key=True)

    class Meta:
        db_table = "currencies"
        constraints: ClassVar[list] = [
            models.CheckConstraint(
                condition=models.Q(code__regex=r"^[A-Z]{3}$"), name="ck_currency_code"
            ),
        ]


class BusinessVocabularyCode(models.Model):
    """A canonical business classification owned by its typed catalogue."""

    id = models.BigAutoField(primary_key=True)
    code = models.CharField(max_length=128, unique=True)

    class Meta:
        abstract = True
        constraints: ClassVar[list] = [
            models.CheckConstraint(
                condition=models.Q(code__regex=r"^[a-z][a-z0-9_]*$"),
                name="ck_%(class)s_code",
            ),
        ]


class SalaryPeriod(BusinessVocabularyCode):
    class Meta(BusinessVocabularyCode.Meta):
        db_table = "salary_periods"


class JobFunction(BusinessVocabularyCode):
    class Meta(BusinessVocabularyCode.Meta):
        db_table = "job_functions"


class SeniorityLevel(BusinessVocabularyCode):
    class Meta(BusinessVocabularyCode.Meta):
        db_table = "seniority_levels"


class EmploymentType(BusinessVocabularyCode):
    class Meta(BusinessVocabularyCode.Meta):
        db_table = "employment_types"


class WorkplaceType(BusinessVocabularyCode):
    class Meta(BusinessVocabularyCode.Meta):
        db_table = "workplace_types"


class OrganizationAIRelationshipType(BusinessVocabularyCode):
    class Meta(BusinessVocabularyCode.Meta):
        db_table = "organization_ai_relationship_types"


class RoleAIRelationshipType(BusinessVocabularyCode):
    class Meta(BusinessVocabularyCode.Meta):
        db_table = "role_ai_relationship_types"


class AffiliationType(BusinessVocabularyCode):
    class Meta(BusinessVocabularyCode.Meta):
        db_table = "affiliation_types"


class OpportunityType(BusinessVocabularyCode):
    class Meta(BusinessVocabularyCode.Meta):
        db_table = "opportunity_types"


class EventKind(BusinessVocabularyCode):
    class Meta(BusinessVocabularyCode.Meta):
        db_table = "event_kinds"


class EventClaimKind(BusinessVocabularyCode):
    class Meta(BusinessVocabularyCode.Meta):
        db_table = "event_claim_kinds"


class ReleaseMaturity(BusinessVocabularyCode):
    class Meta(BusinessVocabularyCode.Meta):
        db_table = "release_maturities"


class ReleaseAccessChannel(BusinessVocabularyCode):
    class Meta(BusinessVocabularyCode.Meta):
        db_table = "release_access_channels"


class ReleaseAvailabilityState(BusinessVocabularyCode):
    class Meta(BusinessVocabularyCode.Meta):
        db_table = "release_availability_states"


class PersonnelChangeType(BusinessVocabularyCode):
    class Meta(BusinessVocabularyCode.Meta):
        db_table = "personnel_change_types"


class ProductType(BusinessVocabularyCode):
    """One product category; reparenting does not change its stable identity."""

    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT,
                               related_name="children")

    class Meta(BusinessVocabularyCode.Meta):
        db_table = "product_types"
        constraints: ClassVar[list] = [
            models.CheckConstraint(condition=models.Q(code__regex=r"^[a-z][a-z0-9_-]*$"),
                                   name="ck_producttype_code"),
            models.CheckConstraint(condition=~models.Q(parent=models.F("id")),
                                   name="ck_producttype_parent_not_self"),
        ]


class ProductRelationshipType(BusinessVocabularyCode):
    class Meta(BusinessVocabularyCode.Meta):
        db_table = "product_relationship_types"


class ModelGatingState(BusinessVocabularyCode):
    class Meta(BusinessVocabularyCode.Meta):
        db_table = "model_gating_states"


class SourceVocabularyCode(models.Model):
    """An exact provider code, never merged with another source by spelling."""

    id = models.BigAutoField(primary_key=True)
    data_source = models.ForeignKey("DataSource", on_delete=models.PROTECT)
    code = models.CharField(max_length=256, db_collation="C")

    class Meta:
        abstract = True
        constraints: ClassVar[list] = [
            models.UniqueConstraint(fields=["data_source", "code"],
                                    name="uq_%(class)s_source_code"),
            models.CheckConstraint(
                condition=~models.Q(code__regex=r"^[[:space:]]|[[:space:]]$|[[:cntrl:]]|^$"),
                name="ck_%(class)s_code"),
        ]


class SoftwareLibrary(SourceVocabularyCode):
    class Meta(SourceVocabularyCode.Meta):
        db_table = "software_libraries"


class ModelTask(SourceVocabularyCode):
    class Meta(SourceVocabularyCode.Meta):
        db_table = "model_tasks"


class AccountVerificationType(SourceVocabularyCode):
    class Meta(SourceVocabularyCode.Meta):
        db_table = "account_verification_types"
        constraints: ClassVar[list] = [
            models.UniqueConstraint(fields=["data_source", "code"],
                                    name="uq_accountverificationtype_source_code"),
            models.CheckConstraint(
                condition=~models.Q(code__regex=r"^[[:space:]]|[[:space:]]$|[[:cntrl:]]"),
                name="ck_accountverificationtype_code"),
        ]


class ProviderLabelType(SourceVocabularyCode):
    class Meta(SourceVocabularyCode.Meta):
        db_table = "provider_label_types"


class ProviderLabelDisplayType(SourceVocabularyCode):
    class Meta(SourceVocabularyCode.Meta):
        db_table = "provider_label_display_types"


class ProviderLinkType(SourceVocabularyCode):
    class Meta(SourceVocabularyCode.Meta):
        db_table = "provider_link_types"


class SourceIdentifierNamespace(models.Model):
    """A source/resource namespace; an empty code means explicitly unscoped."""

    id = models.BigAutoField(primary_key=True)
    data_source = models.ForeignKey("DataSource", on_delete=models.PROTECT)
    subject_kind = models.CharField(max_length=32)
    code = models.CharField(max_length=128, db_collation="C")

    class Meta:
        db_table = "source_identifier_namespaces"
        constraints: ClassVar[list] = [
            models.UniqueConstraint(fields=["data_source", "subject_kind", "code"],
                                    name="uq_identifier_namespace_source_kind_code"),
            models.CheckConstraint(
                condition=models.Q(subject_kind__in=["repository", "model", "lab", "account"]),
                name="ck_identifier_namespace_subject_kind"),
            models.CheckConstraint(
                condition=~models.Q(code__regex=r"^[[:space:]]|[[:space:]]$|[[:cntrl:]]"),
                name="ck_identifier_namespace_code"),
        ]


class ServiceProvider(models.Model):
    """Actual request-service identity, distinct from an original data source."""

    code = models.CharField(max_length=64, primary_key=True)

    class Meta:
        db_table = "service_providers"
        constraints: ClassVar[list] = [
            models.CheckConstraint(
                condition=models.Q(code__regex=r"^[a-z][a-z0-9_.-]*$"),
                name="ck_service_provider_code",
            ),
        ]


class InferenceModel(models.Model):
    """Provider-qualified native API model key; an alias proves no checkpoint."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    service_provider = models.ForeignKey(ServiceProvider, on_delete=models.PROTECT)
    native_model_key = models.CharField(max_length=512)

    class Meta:
        db_table = "inference_models"
        constraints: ClassVar[list] = [
            models.UniqueConstraint(
                fields=["service_provider", "native_model_key"],
                name="uq_inference_model_service_key",
            ),
            models.CheckConstraint(
                condition=~models.Q(
                    native_model_key__regex=r"^[[:space:]]|[[:space:]]$|^$"
                ),
                name="ck_inference_model_native_key",
            ),
        ]


class DefinitionDomain(models.TextChoices):
    ADAPTER = "adapter", "Adapter"
    NORMALIZER = "normalizer", "Normalizer"
    POLICY = "policy", "Policy"
    WORKFLOW = "workflow", "Workflow"
    CONTRACT = "contract", "Contract"
    PROMPT = "prompt", "Prompt"
    EXTRACTION = "extraction", "Extraction"
    QUERY_PACK = "query_pack", "Query pack"
    QUERY_FAMILY = "query_family", "Query family"
    PROVIDER_BOUNDARY = "provider_boundary", "Provider boundary"
    TOOL_BOUNDARY = "tool_boundary", "Tool boundary"
    TAXONOMY = "taxonomy", "Taxonomy"
    SELECTOR = "selector", "Selector"
    RANKING_METHOD = "ranking_method", "Ranking method"
    EVIDENCE_METHOD = "evidence_method", "Evidence method"
    GEOGRAPHY_SCHEME = "geography_scheme", "Geography scheme"
    MEMBERSHIP_METHOD = "membership_method", "Membership method"
    THRESHOLD = "threshold", "Threshold"
    TIME_POLICY = "time_policy", "Time policy"


class DefinitionProvenance(models.TextChoices):
    IDENTITY_ONLY = "identity_only", "Historical identity; body unavailable"
    SOURCE_PINNED = "source_pinned", "Pinned source revision"
    ARCHIVE_PINNED = "archive_pinned", "Pinned evidence archive"


class DefinitionVersion(models.Model):
    """Immutable definition identity and available provenance, without config blobs."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    definition_domain = models.CharField(max_length=64, choices=DefinitionDomain.choices)
    definition_key = models.CharField(max_length=128)
    reported_version_token = models.CharField(max_length=256)
    identity_sha256 = models.CharField(max_length=64, unique=True)
    content_sha256 = models.CharField(max_length=64, null=True)
    source_git_commit = models.CharField(max_length=64, null=True)
    source_path = models.CharField(max_length=512, null=True)
    evidence_archive = models.ForeignKey(
        "CollectionEvidenceArchive", null=True, on_delete=models.PROTECT
    )
    provenance_state = models.CharField(max_length=24, choices=DefinitionProvenance.choices)

    class Meta:
        db_table = "definition_versions"
        constraints: ClassVar[list] = [
            models.CheckConstraint(
                condition=models.Q(definition_domain__in=DefinitionDomain.values),
                name="ck_definition_domain",
            ),
            models.CheckConstraint(
                condition=~models.Q(
                    definition_key__regex=r"^[[:space:]]|[[:space:]]$|^$"
                ) & models.Q(reported_version_token__regex=r"[^[:space:]]"),
                name="ck_definition_identity_tokens",
            ),
            models.CheckConstraint(
                condition=models.Q(identity_sha256__regex=r"^[0-9a-f]{64}$")
                & (
                    models.Q(content_sha256__isnull=True)
                    | models.Q(content_sha256__regex=r"^[0-9a-f]{64}$")
                ),
                name="ck_definition_hashes",
            ),
            models.CheckConstraint(
                condition=models.Q(source_git_commit__isnull=True)
                | models.Q(source_git_commit__regex=r"^([0-9a-f]{40}|[0-9a-f]{64})$"),
                name="ck_definition_source_commit",
            ),
            models.CheckConstraint(
                condition=models.Q(source_path__isnull=True)
                | (
                    ~models.Q(source_path__regex=r"^[[:space:]/]|[[:space:]]$|^$")
                    & ~models.Q(source_path__regex=r"(^|/)\.\.(/|$)|[\r\n]")
                ),
                name="ck_definition_source_path",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        provenance_state=DefinitionProvenance.IDENTITY_ONLY,
                        content_sha256__isnull=True,
                        source_git_commit__isnull=True,
                        source_path__isnull=True,
                        evidence_archive__isnull=True,
                    )
                    | models.Q(
                        provenance_state=DefinitionProvenance.SOURCE_PINNED,
                        content_sha256__isnull=False,
                        source_git_commit__isnull=False,
                        source_path__isnull=False,
                    )
                    | models.Q(
                        provenance_state=DefinitionProvenance.ARCHIVE_PINNED,
                        content_sha256__isnull=False,
                        evidence_archive__isnull=False,
                    )
                ),
                name="ck_definition_provenance_shape",
            ),
        ]


class WorkflowStage(models.Model):
    """A stable stage identity belonging to one workflow or contract version."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workflow_version = models.ForeignKey(DefinitionVersion, on_delete=models.PROTECT)
    stage_key = models.CharField(max_length=200)

    class Meta:
        db_table = "workflow_stages"
        constraints: ClassVar[list] = [
            models.UniqueConstraint(
                fields=["workflow_version", "stage_key"], name="uq_workflow_version_stage"
            ),
            models.CheckConstraint(
                condition=~models.Q(stage_key__regex=r"^[[:space:]]|[[:space:]]$|^$"),
                name="ck_workflow_stage_key",
            ),
        ]


# ============================================================================
# Enum-family lookup tables (i18n-friendly)
# ============================================================================


class PostTypeKey(models.Model):
    """Lookup table for post_type vocabulary (release, update, review, etc.)."""

    key = models.CharField(
        max_length=64,
        primary_key=True,
        db_collation="case_insensitive",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "post_type_keys"
        ordering = ["key"]

    def __str__(self) -> str:
        return self.key


class PostTypeLabel(models.Model):
    pk = models.CompositePrimaryKey("post_type", "lang")
    post_type = models.ForeignKey(
        PostTypeKey,
        on_delete=models.CASCADE,
        related_name="labels",
        db_column="key",
        to_field="key",
    )
    lang = models.TextField()
    label = models.TextField()

    class Meta:
        db_table = "post_type_labels"


class ProductLabelKey(models.Model):
    """Lookup vocabulary for independent product-feedback labels."""

    key = models.CharField(
        max_length=64,
        primary_key=True,
        db_collation="case_insensitive",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "product_label_keys"
        ordering = ["key"]


class ProductLabelLabel(models.Model):
    pk = models.CompositePrimaryKey("product_label", "lang")
    product_label = models.ForeignKey(
        ProductLabelKey,
        on_delete=models.CASCADE,
        related_name="labels",
        db_column="key",
        to_field="key",
    )
    lang = models.TextField()
    label = models.TextField()

    class Meta:
        db_table = "product_label_labels"


class AudienceTopicScheme(models.Model):
    """A versioned, normalized manifest for AI-audience topic concepts."""

    key = models.CharField(
        max_length=128,
        primary_key=True,
        db_collation="case_insensitive",
    )
    revision = models.PositiveSmallIntegerField(default=1)
    manifest_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "audience_topic_schemes"
        ordering = ["key"]


class AudienceTopicConcept(models.Model):
    """A stable concept identity within one Audience Topics scheme."""

    id = models.BigAutoField(primary_key=True)
    scheme = models.ForeignKey(
        AudienceTopicScheme,
        on_delete=models.PROTECT,
        related_name="concepts",
        db_column="scheme_key",
        to_field="key",
    )
    key = models.CharField(max_length=64, db_collation="case_insensitive")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "audience_topic_concepts"
        ordering = ["scheme_id", "key"]
        constraints = [
            models.UniqueConstraint(
                fields=["scheme", "key"],
                name="uq_audience_topic_scheme_key",
            )
        ]


class AudienceTopicLabel(models.Model):
    """Revisioned locale display copy; concepts retain their identity."""

    pk = models.CompositePrimaryKey("concept", "revision", "lang")
    concept = models.ForeignKey(
        AudienceTopicConcept,
        on_delete=models.CASCADE,
        related_name="labels",
        db_column="concept_id",
    )
    revision = models.PositiveSmallIntegerField(default=1)
    lang = models.CharField(max_length=16)
    label = models.TextField()

    class Meta:
        db_table = "audience_topic_labels"


class GeopoliticalModeKey(models.Model):
    """Versioned, multi-label geopolitical mode vocabulary."""

    key = models.CharField(
        max_length=64,
        primary_key=True,
        db_collation="case_insensitive",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "geopolitical_mode_keys"
        ordering = ["key"]


class GeopoliticalModeLabel(models.Model):
    pk = models.CompositePrimaryKey("geopolitical_mode", "lang")
    geopolitical_mode = models.ForeignKey(
        GeopoliticalModeKey,
        on_delete=models.CASCADE,
        related_name="labels",
        db_column="key",
        to_field="key",
    )
    lang = models.CharField(max_length=16)
    label = models.TextField()

    class Meta:
        db_table = "geopolitical_mode_labels"


class NationalStanceKey(models.Model):
    """Future-facing China/U.S. national-stance direction vocabulary."""

    key = models.CharField(
        max_length=64,
        primary_key=True,
        db_collation="case_insensitive",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "national_stance_keys"
        ordering = ["key"]


class NationalStanceLabel(models.Model):
    pk = models.CompositePrimaryKey("national_stance", "lang")
    national_stance = models.ForeignKey(
        NationalStanceKey,
        on_delete=models.CASCADE,
        related_name="labels",
        db_column="key",
        to_field="key",
    )
    lang = models.CharField(max_length=16)
    label = models.TextField()

    class Meta:
        db_table = "national_stance_labels"


class UntrackedBrandPromotionKey(models.Model):
    """Current post-level Untracked Brand Promotions vocabulary."""

    key = models.CharField(
        max_length=64,
        primary_key=True,
        db_collation="case_insensitive",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "untracked_brand_promotion_keys"
        ordering = ["key"]


class UntrackedBrandPromotionLabel(models.Model):
    pk = models.CompositePrimaryKey("untracked_brand_promotion", "lang")
    untracked_brand_promotion = models.ForeignKey(
        UntrackedBrandPromotionKey,
        on_delete=models.CASCADE,
        related_name="labels",
        db_column="key",
        to_field="key",
    )
    lang = models.CharField(max_length=16)
    label = models.TextField()

    class Meta:
        db_table = "untracked_brand_promotion_labels"


class SentimentKey(models.Model):
    """Lookup table for sentiment vocabulary (positive, negative, mixed, neutral)."""

    key = models.CharField(
        max_length=64,
        primary_key=True,
        db_collation="case_insensitive",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "sentiment_keys"
        ordering = ["key"]

    def __str__(self) -> str:
        return self.key


class SentimentLabel(models.Model):
    pk = models.CompositePrimaryKey("sentiment", "lang")
    sentiment = models.ForeignKey(
        SentimentKey,
        on_delete=models.CASCADE,
        related_name="labels",
        db_column="key",
        to_field="key",
    )
    lang = models.TextField()
    label = models.TextField()

    class Meta:
        db_table = "sentiment_labels"


class DiscourseKey(models.Model):
    """9-way pragmatic-register vocabulary (genuine_hype, sarcasm, dunk, etc.)."""

    key = models.CharField(
        max_length=64,
        primary_key=True,
        db_collation="case_insensitive",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "discourse_keys"
        ordering = ["key"]

    def __str__(self) -> str:
        return self.key


class DiscourseLabel(models.Model):
    pk = models.CompositePrimaryKey("discourse", "lang")
    discourse = models.ForeignKey(
        DiscourseKey,
        on_delete=models.CASCADE,
        related_name="labels",
        db_column="key",
        to_field="key",
    )
    lang = models.TextField()
    label = models.TextField()

    class Meta:
        db_table = "discourse_labels"


class NationalismKey(models.Model):
    """6-step nationalism scale shared across both axes (china / us).

    Keys: none, mild_pro, pro, constructive_critical, anti, mixed.
    """

    key = models.CharField(
        max_length=64,
        primary_key=True,
        db_collation="case_insensitive",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "nationalism_keys"
        ordering = ["key"]

    def __str__(self) -> str:
        return self.key


class NationalismLabel(models.Model):
    pk = models.CompositePrimaryKey("nationalism", "lang")
    nationalism = models.ForeignKey(
        NationalismKey,
        on_delete=models.CASCADE,
        related_name="labels",
        db_column="key",
        to_field="key",
    )
    lang = models.TextField()
    label = models.TextField()

    class Meta:
        db_table = "nationalism_labels"


class Role(models.Model):
    """Roles vocabulary (official, researcher, executive, investor, etc.)."""

    key = models.CharField(
        max_length=64,
        primary_key=True,
        db_collation="case_insensitive",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "roles"
        ordering = ["key"]

    def __str__(self) -> str:
        return self.key


class RoleLabel(models.Model):
    pk = models.CompositePrimaryKey("role", "lang")
    role = models.ForeignKey(
        Role,
        on_delete=models.CASCADE,
        related_name="labels",
        db_column="key",
        to_field="key",
    )
    lang = models.TextField()
    label = models.TextField()

    class Meta:
        db_table = "role_labels"


class UnsanctionedFlagKey(models.Model):
    """Lookup table for unsanctioned flag vocabulary. No label table."""

    key = models.CharField(
        max_length=64,
        primary_key=True,
        db_collation="case_insensitive",
    )

    class Meta:
        db_table = "unsanctioned_flag_keys"
        ordering = ["key"]

    def __str__(self) -> str:
        return self.key


# ============================================================================
# Brands
# ============================================================================


class Brand(models.Model):
    nickname = models.CharField(
        max_length=64,
        primary_key=True,
        db_collation="case_insensitive",
    )
    display_name = models.TextField(blank=True, null=True)
    accent_color = models.TextField(blank=True, null=True)
    is_sentinel = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    display_name_en = models.TextField(blank=True, null=True)
    display_name_zh_cn = models.TextField(blank=True, null=True)

    class Meta:
        db_table = "brands"
        ordering = ["nickname"]

    def __str__(self) -> str:
        return self.nickname

class MaterializationState(models.Model):
    """Current publication of one versioned, rebuildable derived dataset."""

    dataset_key = models.CharField(max_length=160, primary_key=True, db_collation="C")
    source_generation = models.PositiveBigIntegerField(default=0)
    published_generation = models.PositiveBigIntegerField(null=True)
    dirty_since = models.DateTimeField(null=True)
    refresh_generation = models.PositiveBigIntegerField(null=True)
    refresh_dirty_since = models.DateTimeField(null=True)
    dirty_post_ids = ArrayField(models.TextField(db_collation="C"), null=True)
    refresh_dirty_post_ids = ArrayField(models.TextField(db_collation="C"), null=True)
    cutoff = models.DateTimeField(null=True)
    refreshed_at = models.DateTimeField(null=True)

    class Meta:
        db_table = "materialization_state"
        constraints: ClassVar[list] = [
            models.CheckConstraint(
                condition=models.Q(dataset_key__regex=r"^[a-z][a-z0-9_.-]*\.v[1-9][0-9]*$"),
                name="ck_materialization_key",
            ),
            models.CheckConstraint(
                condition=models.Q(published_generation__isnull=True)
                | models.Q(published_generation__lte=models.F("source_generation")),
                name="ck_materialization_generation",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    published_generation__isnull=True,
                    cutoff__isnull=True,
                    refreshed_at__isnull=True,
                )
                | models.Q(
                    published_generation__isnull=False,
                    cutoff__isnull=False,
                    refreshed_at__isnull=False,
                ),
                name="ck_materialization_publication",
            ),
        ]


class HomeBrandTimeCount(models.Model):
    """Read-only mapping of native materialized post/brand counts."""

    pk = models.CompositePrimaryKey("brand_id", "bucket_start", "legacy_flag", "promotion_flag")
    # The view's canonical Brand nickname has no foreign-key constraint.
    brand_id = models.CharField(max_length=64, db_collation="case_insensitive")
    bucket_start = models.DateTimeField()
    legacy_flag = models.BooleanField()
    promotion_flag = models.BooleanField()
    post_count = models.BigIntegerField()

    class Meta:
        managed = False
        db_table = "home_brand_time_counts"


# ============================================================================
# Companies
# ============================================================================


class Company(models.Model):
    nickname = models.CharField(
        max_length=64,
        primary_key=True,
        db_collation="case_insensitive",
    )
    hq_geolocation = models.ForeignKey(
        "Geolocation", on_delete=models.PROTECT,
        related_name="headquartered_companies", blank=True, null=True,
    )
    accent_color = models.TextField(blank=True, null=True)
    description = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "companies"
        ordering = ["nickname"]

    def __str__(self) -> str:
        return self.nickname

    @property
    def label(self) -> str:
        from core.company_labels import company_label_for

        return company_label_for(self, "und")


class CompanyLabel(models.Model):
    """One current company display label for a registered locale."""

    company = models.ForeignKey(
        Company, on_delete=models.CASCADE, related_name="labels"
    )
    locale = models.ForeignKey(
        Locale, on_delete=models.PROTECT, related_name="company_labels"
    )
    label = models.TextField()

    class Meta:
        db_table = "company_labels"
        constraints = [
            models.UniqueConstraint(
                fields=["company", "locale"], name="uq_company_label_locale"
            ),
            models.CheckConstraint(
                condition=~models.Q(label=""), name="ck_company_label_nonempty"
            ),
        ]


# ============================================================================
# HF orgs
# ============================================================================


# ============================================================================
# Accounts
# ============================================================================


@dataclass(frozen=True)
class AccountObservationOutcome:
    account: Account | None
    created: bool
    applied_fields: tuple[str, ...]
    unchanged_fields: tuple[str, ...]
    rejected_fields: dict[str, str]
    identity_rejected: bool = False


_ACCOUNT_COUNT_FIELDS = {
    "followers_count",
    "following_count",
    "favourites_count",
    "statuses_count",
    "media_count",
    "fast_followers_count",
    "username_changes_count",
}
_ACCOUNT_BIGINT_FIELDS = {
    "username_changes_last_changed_at_msec",
    "verification_info_reason_verified_since_msec",
}
_ACCOUNT_YEAR_FIELDS = {
    "verification_info_reason_override_verified_year",
}
_ACCOUNT_BOOLEAN_FIELDS = {
    "verified",
    "is_blue_verified",
    "protected",
    "location_accurate",
    "created_country_accurate",
    "verification_info_is_identity_verified",
    "unavailable",
}
_ACCOUNT_URL_FIELDS = {
    "affiliate_label_badge_url",
    "affiliate_label_url",
    "learn_more_url",
    "identity_profile_label_badge_url",
    "identity_profile_label_url",
}
_ACCOUNT_SHORT_TEXT_FIELDS = {
    "handle": 64,
    "affiliate_label_url_type": 128,
    "affiliate_label_user_label_display_type": 128,
    "affiliate_label_user_label_type": 128,
    "affiliate_username": 64,
    "source": 128,
    "identity_profile_label_url_type": 128,
    "identity_profile_label_user_label_display_type": 128,
    "identity_profile_label_user_label_type": 128,
    "verification_info_id": 128,
}
_ACCOUNT_TEXT_FIELDS = {
    "display_name",
    "affiliate_label_description",
    "account_based_in",
    "identity_profile_label_description",
    "identity_profile_label_long_description",
    "verified_type",
    "profile_picture",
    "location",
    "description",
    "profile_bio_text",
    "unavailable_reason",
}
_AFFILIATE_LABEL_FIELDS = {
    "affiliate_label_badge_url",
    "affiliate_label_description",
    "affiliate_label_url",
    "affiliate_label_url_type",
    "affiliate_label_user_label_display_type",
    "affiliate_label_user_label_type",
}
_IDENTITY_LABEL_FIELDS = {
    "identity_profile_label_badge_url",
    "identity_profile_label_description",
    "identity_profile_label_long_description",
    "identity_profile_label_url",
    "identity_profile_label_url_type",
    "identity_profile_label_user_label_display_type",
    "identity_profile_label_user_label_type",
}
_ABOUT_ONLY_FIELDS = {
    "account_based_in",
    "location_accurate",
    "created_country_accurate",
    "learn_more_url",
    "affiliate_username",
    "source",
    "username_changes_count",
    "username_changes_last_changed_at_msec",
    "verification_info_id",
    "verification_info_is_identity_verified",
    "verification_info_reason_override_verified_year",
    "verification_info_reason_verified_since_msec",
    "unavailable",
    "unavailable_reason",
    "account_based_in_fetched_at",
    *_IDENTITY_LABEL_FIELDS,
}
_POST_FIELDS = {
    "handle",
    "display_name",
    "created_at",
    "verified",
    "followers_count",
    "following_count",
    "favourites_count",
    "statuses_count",
    "media_count",
    "fast_followers_count",
    "is_blue_verified",
    "protected",
    "verified_type",
    "profile_picture",
    "location",
    "description",
    "profile_bio_text",
    *_AFFILIATE_LABEL_FIELDS,
}
_WRITER_FIELDS = {
    "post": _POST_FIELDS,
    "list": {"handle", "display_name"},
    "seed": {"handle", "display_name"},
    "user_about": {
        "handle",
        "display_name",
        "created_at",
        "verified",
        "is_blue_verified",
        "protected",
        "profile_picture",
        *_AFFILIATE_LABEL_FIELDS,
        *_ABOUT_ONLY_FIELDS,
    },
}


def _contains_control(value: str, *, allow_layout: bool = False) -> bool:
    allowed = {"\t", "\n", "\r"} if allow_layout else set()
    return any(
        (ord(character) < 32 and character not in allowed)
        or ord(character) == 127
        for character in value
    )


def _validate_account_field(
    field_name: str,
    value: Any,
    *,
    observed_at: datetime,
) -> tuple[Any, str | None]:
    if value is None:
        return None, None
    if field_name in _ACCOUNT_COUNT_FIELDS:
        if type(value) is not int or value < 0 or value > 2_147_483_647:
            return None, "invalid_nonnegative_integer"
        return value, None
    if field_name in _ACCOUNT_BIGINT_FIELDS:
        if type(value) is not int or value < 0 or value > 9_223_372_036_854_775_807:
            return None, "invalid_nonnegative_bigint"
        return value, None
    if field_name in _ACCOUNT_YEAR_FIELDS:
        if (
            type(value) is not int
            or value < 2006
            or value > observed_at.year + 1
        ):
            return None, "invalid_year"
        return value, None
    if field_name in _ACCOUNT_BOOLEAN_FIELDS:
        if type(value) is not bool:
            return None, "invalid_boolean"
        return value, None
    if field_name in _ACCOUNT_URL_FIELDS:
        if not isinstance(value, str) or len(value) > 2_048 or _contains_control(value):
            return None, "invalid_url"
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return None, "invalid_url"
        return value, None
    if field_name == "created_at":
        if not isinstance(value, datetime) or timezone.is_naive(value):
            return None, "invalid_datetime"
        if value < datetime(2006, 3, 21, tzinfo=value.tzinfo):
            return None, "invalid_datetime"
        if value > observed_at + timedelta(days=1):
            return None, "invalid_datetime"
        return value, None
    if field_name == "account_based_in_fetched_at":
        if not isinstance(value, datetime) or timezone.is_naive(value):
            return None, "invalid_datetime"
        if value > observed_at + timedelta(minutes=5):
            return None, "invalid_datetime"
        return value, None
    if field_name in _ACCOUNT_SHORT_TEXT_FIELDS:
        if not isinstance(value, str):
            return None, "invalid_string"
        if not value or value != value.strip() or _contains_control(value):
            return None, "invalid_string"
        if len(value) > _ACCOUNT_SHORT_TEXT_FIELDS[field_name]:
            return None, "too_long"
        if field_name == "handle" and (
            value.startswith("@")
            or any(character.isspace() for character in value)
        ):
            return None, "invalid_handle"
        return value, None
    if field_name in _ACCOUNT_TEXT_FIELDS:
        if not isinstance(value, str) or _contains_control(value, allow_layout=True):
            return None, "invalid_string"
        if value != value.strip():
            return None, "invalid_string"
        return value, None
    return None, "unsupported_field"




class Geolocation(models.Model):
    """One shared place; provider identifiers are metadata, never domain keys."""

    class Kind(models.IntegerChoices):
        WORLD = 1, "World"
        CONTINENT = 2, "Continent"
        REGION = 3, "Geographic region"
        COUNTRY_AREA = 4, "Country or area"
        ADMINISTRATIVE = 5, "Administrative subdivision"
        POPULATED_PLACE = 6, "Populated place"
        POINT = 7, "Other geographic feature"

    geonames_id = models.PositiveBigIntegerField(unique=True, null=True, blank=True)
    place_kind = models.PositiveSmallIntegerField(choices=Kind.choices)
    iso2_country_code = models.CharField(max_length=2, null=True, blank=True)
    country = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="country_places",
    )
    administrative_parent = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="administrative_children",
    )
    geographical_parent = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="geographical_children",
    )
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    time_zone = models.ForeignKey(TimeZone, null=True, blank=True, on_delete=models.PROTECT)
    source_archive = models.ForeignKey(
        "CollectionEvidenceArchive", on_delete=models.PROTECT, related_name="geolocations",
    )
    refreshed_at = models.DateTimeField(default=timezone.now)
    current_policy = models.ForeignKey(
        "GeolocationPolicy", null=True, blank=True, on_delete=models.PROTECT, related_name="current_for",
    )

    class Meta:
        db_table = "geolocations"
        constraints: ClassVar[list] = [
            models.CheckConstraint(condition=models.Q(place_kind__in=range(1, 8)), name="ck_geolocation_kind"),
            models.CheckConstraint(
                condition=models.Q(geonames_id__isnull=True) | models.Q(geonames_id__gt=0),
                name="ck_geolocation_external_id",
            ),
            models.CheckConstraint(
                condition=models.Q(iso2_country_code__isnull=True)
                | models.Q(iso2_country_code__regex=r"^[A-Z]{2}$", place_kind=4),
                name="ck_geolocation_iso_metadata",
            ),
            # Partial uniqueness intentionally cannot serve as a PostgreSQL FK target.
            models.UniqueConstraint(
                fields=["iso2_country_code"], condition=models.Q(iso2_country_code__isnull=False),
                name="uq_geolocation_iso_metadata",
            ),
            models.CheckConstraint(
                condition=models.Q(latitude__isnull=True, longitude__isnull=True)
                | models.Q(latitude__isnull=False, longitude__isnull=False,
                           latitude__range=(-90, 90), longitude__range=(-180, 180)),
                name="ck_geolocation_coordinates",
            ),
            *[models.CheckConstraint(
                condition=models.Q(**{field + "__isnull": True}) | ~models.Q(**{field: models.F("pk")}),
                name="ck_geolocation_" + name,
            ) for field, name in (
                ("country", "country_self"), ("administrative_parent", "admin_self"),
                ("geographical_parent", "geo_self"),
            )],
        ]


class GeolocationAlternateName(models.Model):
    """One attested spelling in one locale, including a preferred place label."""

    geolocation = models.ForeignKey(Geolocation, on_delete=models.PROTECT, related_name="alternate_names")
    locale = models.ForeignKey(Locale, on_delete=models.PROTECT)
    name = models.TextField()
    geonames_alternate_name_id = models.PositiveBigIntegerField(unique=True, null=True, blank=True)
    is_preferred = models.BooleanField(default=False)
    is_short = models.BooleanField(default=False)
    is_historical = models.BooleanField(default=False)
    source_archive = models.ForeignKey("CollectionEvidenceArchive", on_delete=models.PROTECT)

    class Meta:
        db_table = "geolocation_alternate_names"
        constraints: ClassVar[list] = [
            models.UniqueConstraint(fields=["geolocation", "locale", "name"], name="uq_geolocation_name_locale"),
            models.CheckConstraint(condition=~models.Q(name__regex=r"^\s*$"), name="ck_geolocation_name_wording"),
            models.CheckConstraint(
                condition=models.Q(geonames_alternate_name_id__isnull=True)
                | models.Q(geonames_alternate_name_id__gt=0), name="ck_geolocation_name_external_id",
            ),
        ]


class GeolocationPolicy(models.Model):
    """One immutable local decision; provider refresh cannot replace it."""

    class DisputeState(models.IntegerChoices):
        UNSPECIFIED = 0, "Not assessed"
        DISPUTED = 1, "Disputed"
        NOT_DISPUTED = 2, "Not disputed"

    class Attribution(models.IntegerChoices):
        PROVIDER = 0, "Use provider attribution"
        OVERRIDE = 1, "Use explicit local country or area"
        WITHHOLD = 2, "Withhold country attribution"

    class DisplayRelationship(models.IntegerChoices):
        NONE = 0, "No display parent"
        SPECIAL_ADMINISTRATIVE_REGION = 1, "Special administrative region"
        OWNER_DISPLAY_CONTEXT = 2, "Owner-selected display context"
        US_INSULAR_AREA = 3, "US insular area"
        FRENCH_OVERSEAS = 4, "French overseas arrangement"
        BRITISH_OVERSEAS_TERRITORY = 5, "British Overseas Territory"
        CROWN_DEPENDENCY = 6, "Crown Dependency"
        KINGDOM_CONSTITUENT_COUNTRY = 7, "Kingdom constituent country"
        NETHERLANDS_PUBLIC_BODY = 8, "Netherlands public body"

    class FlagMode(models.IntegerChoices):
        PLACE = 0, "Place flag"
        DISPLAY_PARENT = 1, "Display parent flag"
        HIDDEN = 2, "No flag"

    class LabelMode(models.IntegerChoices):
        NAME = 0, "Localized name"
        CODE_AND_NAME = 1, "Area code and localized name"

    geolocation = models.ForeignKey(Geolocation, on_delete=models.PROTECT, related_name="policies")
    supersedes = models.OneToOneField("self", null=True, blank=True, on_delete=models.PROTECT, related_name="successor")
    actor = models.ForeignKey(Actor, on_delete=models.PROTECT)
    decided_at = models.DateTimeField()
    source_archive = models.ForeignKey("CollectionEvidenceArchive", on_delete=models.PROTECT)
    dispute_state = models.PositiveSmallIntegerField(choices=DisputeState.choices, default=0)
    country_attribution = models.PositiveSmallIntegerField(choices=Attribution.choices, default=0)
    country = models.ForeignKey(Geolocation, null=True, blank=True, on_delete=models.PROTECT, related_name="attribution_policies")
    display_relationship = models.PositiveSmallIntegerField(choices=DisplayRelationship.choices, default=0)
    display_parent = models.ForeignKey(Geolocation, null=True, blank=True, on_delete=models.PROTECT, related_name="display_policies")
    flag_mode = models.PositiveSmallIntegerField(choices=FlagMode.choices, default=0)
    label_mode = models.PositiveSmallIntegerField(choices=LabelMode.choices, default=0)

    class Meta:
        db_table = "geolocation_policies"
        constraints: ClassVar[list] = [
            models.UniqueConstraint(fields=["geolocation"], condition=models.Q(supersedes__isnull=True), name="uq_geolocation_policy_root"),
            models.CheckConstraint(condition=models.Q(dispute_state__in=[0, 1, 2]), name="ck_geolocation_dispute_state"),
            models.CheckConstraint(condition=models.Q(country_attribution__in=[0, 1, 2]), name="ck_geolocation_attribution"),
            models.CheckConstraint(condition=models.Q(display_relationship__in=range(9)), name="ck_geolocation_display_relation"),
            models.CheckConstraint(condition=models.Q(flag_mode__in=[0, 1, 2]), name="ck_geolocation_flag_mode"),
            models.CheckConstraint(condition=models.Q(label_mode__in=[0, 1]), name="ck_geolocation_label_mode"),
            models.CheckConstraint(
                condition=models.Q(country_attribution=1, country__isnull=False)
                | models.Q(country_attribution__in=[0, 2], country__isnull=True),
                name="ck_geolocation_policy_country",
            ),
            models.CheckConstraint(
                condition=models.Q(display_relationship=0, display_parent__isnull=True)
                | models.Q(display_relationship__gt=0, display_parent__isnull=False),
                name="ck_geolocation_policy_parent",
            ),
            models.CheckConstraint(condition=~models.Q(flag_mode=1) | models.Q(display_parent__isnull=False), name="ck_geolocation_parent_flag"),
            models.CheckConstraint(condition=models.Q(display_parent__isnull=True) | ~models.Q(display_parent=models.F("geolocation")), name="ck_geolocation_policy_self"),
        ]












class AccountBasedInMapping(models.Model):
    value = models.TextField(primary_key=True)
    geolocation = models.ForeignKey(
        Geolocation, on_delete=models.PROTECT,
        related_name="based_in_mappings", blank=True, null=True,
    )
    review_note = models.TextField()

    class Meta:
        db_table = "account_based_in_mappings"


class XAccountManager(models.Manager):
    """Explicit adapter for existing X-only callers; generic identity uses objects."""
    def get_queryset(self):
        return super().get_queryset().filter(data_source_id="x")

    def create(self, **kwargs):
        kwargs.setdefault("data_source_id", "x")
        return super().create(**kwargs)


class XAccountDetail(models.Model):
    """Optional current X profile fields; historical profiles stay in snapshots."""

    account = models.OneToOneField(
        "Account", primary_key=True, db_column="account_key",
        on_delete=models.CASCADE, related_name="x_details",
    )
    favourites_count = models.IntegerField(blank=True, null=True)
    statuses_count = models.IntegerField(blank=True, null=True)
    media_count = models.IntegerField(blank=True, null=True)
    fast_followers_count = models.IntegerField(blank=True, null=True)
    is_blue_verified = models.BooleanField(blank=True, null=True)
    verified_type = models.ForeignKey(AccountVerificationType, blank=True, null=True, on_delete=models.PROTECT, related_name="+")
    protected = models.BooleanField(blank=True, null=True)
    affiliate_label_badge_url = models.URLField(max_length=2048, blank=True, null=True)
    affiliate_label_description = models.TextField(blank=True, null=True)
    affiliate_label_url = models.URLField(max_length=2048, blank=True, null=True)
    affiliate_label_url_type = models.ForeignKey(ProviderLinkType, blank=True, null=True, on_delete=models.PROTECT, related_name="+")
    affiliate_label_user_label_display_type = models.ForeignKey(ProviderLabelDisplayType, blank=True, null=True, on_delete=models.PROTECT, related_name="+")
    affiliate_label_user_label_type = models.ForeignKey(ProviderLabelType, blank=True, null=True, on_delete=models.PROTECT, related_name="+")
    location_accurate = models.BooleanField(blank=True, null=True)
    learn_more_url = models.URLField(max_length=2048, blank=True, null=True)
    affiliate_username = models.CharField(max_length=64, blank=True, null=True)
    source = models.CharField(max_length=128, blank=True, null=True)
    username_changes_count = models.PositiveIntegerField(blank=True, null=True)
    username_changes_last_changed_at_msec = models.PositiveBigIntegerField(
        blank=True, null=True
    )
    created_country_accurate = models.BooleanField(blank=True, null=True)
    verification_info_id = models.CharField(
        max_length=128, blank=True, null=True
    )
    verification_info_is_identity_verified = models.BooleanField(
        blank=True, null=True
    )
    verification_info_reason_verified_since_msec = models.PositiveBigIntegerField(
        blank=True, null=True
    )
    verification_info_reason_override_verified_year = models.PositiveSmallIntegerField(
        blank=True, null=True
    )
    identity_profile_label_badge_url = models.URLField(
        max_length=2048, blank=True, null=True
    )
    identity_profile_label_description = models.TextField(blank=True, null=True)
    identity_profile_label_long_description = models.TextField(blank=True, null=True)
    identity_profile_label_url = models.URLField(
        max_length=2048, blank=True, null=True
    )
    identity_profile_label_url_type = models.ForeignKey(ProviderLinkType, blank=True, null=True, on_delete=models.PROTECT, related_name="+")
    identity_profile_label_user_label_display_type = models.ForeignKey(ProviderLabelDisplayType, blank=True, null=True, on_delete=models.PROTECT, related_name="+")
    identity_profile_label_user_label_type = models.ForeignKey(ProviderLabelType, blank=True, null=True, on_delete=models.PROTECT, related_name="+")
    account_based_in_fetched_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        db_table = "x_account_details"


X_DETAIL_FIELDS = frozenset(
    name for field in XAccountDetail._meta.concrete_fields
    if field.name != "account" for name in (field.name, field.attname)
)


def _x_detail_property(name):
    def read(account):
        pending = account.__dict__.get("_x_detail_values", {})
        if name in pending:
            return pending[name]
        if account._state.adding:
            return None
        try:
            return getattr(account.x_details, name)
        except XAccountDetail.DoesNotExist:
            return None

    def write(account, value):
        account.__dict__.setdefault("_x_detail_values", {})[name] = value

    return property(read, write)


class Account(models.Model):
    account_key = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    data_source = models.ForeignKey("DataSource", on_delete=models.PROTECT)
    external_identifier = models.TextField(default="")
    normalized_identifier = models.TextField(default="", db_collation="C")
    identifier_kind = models.CharField(max_length=32, default="provider_id")
    normalized_handle = models.TextField(null=True, db_collation="C")
    account_kind = models.CharField(max_length=24, default="unknown")
    provider_metadata = models.JSONField(default=dict)
    objects = models.Manager()
    x = XAccountManager()
    author_id = models.TextField(unique=True, null=True)

    def save(self, *args, **kwargs):
        alias = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        kwargs["using"] = alias
        with transaction.atomic(using=alias):
            from core.account_identity import normalize_account
            normalize_account(self)
            pending = self.__dict__.get("_x_detail_values", {})
            requested = kwargs.get("update_fields")
            detail_fields = set(pending) if requested is None else set(pending) & set(requested)
            if detail_fields and self.data_source_id != "x":
                raise ValueError("X details belong only to X accounts")
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = (set(kwargs["update_fields"]) - X_DETAIL_FIELDS) | {"data_source", "external_identifier", "normalized_identifier", "identifier_kind", "normalized_handle", "account_kind", "author_id"}
            result = super().save(*args, **kwargs)
            if detail_fields:
                detail, created = XAccountDetail.objects.using(self._state.db).get_or_create(
                    account=self, defaults={name: pending[name] for name in detail_fields}
                )
                if not created:
                    for name in detail_fields:
                        setattr(detail, name, pending[name])
                    detail.save(using=self._state.db, update_fields=detail_fields)
                for name in detail_fields:
                    pending.pop(name)
                self._state.fields_cache.pop("x_details", None)
            return result

    def refresh_from_db(self, *args, **kwargs):
        result = super().refresh_from_db(*args, **kwargs)
        # Loading a deferred shared field must not discard pending X evidence.
        if kwargs.get("fields") is None:
            self.__dict__.pop("_x_detail_values", None)
        self._state.fields_cache.pop("x_details", None)
        return result

    handle = models.TextField(
        db_collation="C",
        blank=True,
        null=True,
    )
    display_name = models.TextField(blank=True, null=True)
    bio = models.TextField(blank=True, null=True)
    bio_fetched_at = models.DateTimeField(blank=True, null=True)
    verified = models.BooleanField(default=False)
    bio_contains_brand = models.BooleanField(blank=True, null=True)
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)
    source_query_ids = models.TextField(blank=True, null=True)
    notes = models.TextField(blank=True, null=True)
    # Migration 039 — inline author metadata from tweet payloads
    followers_count = models.IntegerField(blank=True, null=True)
    following_count = models.IntegerField(blank=True, null=True)
    profile_picture = models.TextField(blank=True, null=True)
    profile_location = models.ForeignKey(
        Geolocation, on_delete=models.PROTECT,
        related_name="profile_accounts", blank=True, null=True,
    )
    based_in_location = models.ForeignKey(
        Geolocation, on_delete=models.PROTECT,
        related_name="based_in_accounts", blank=True, null=True,
    )
    description = models.TextField(blank=True, null=True)
    profile_bio_text = models.TextField(blank=True, null=True)
    followers_fetched_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(blank=True, null=True)
    unavailable = models.BooleanField(blank=True, null=True)
    unavailable_reason = models.TextField(blank=True, null=True)

    class Meta:
        db_table = "accounts"
        indexes = [
            models.Index(fields=["handle"], name="idx_accounts_handle"),
            models.Index(fields=["last_seen_at"], name="idx_accounts_last_seen_at"),
            models.Index(
                fields=["data_source", "last_seen_at", "account_key"],
                name="idx_accounts_src_last_seen_key",
            ),
        ]
        ordering = ["handle"]
        constraints = [
            models.UniqueConstraint(fields=["data_source", "normalized_identifier"], name="uq_account_source_identifier"),
            models.UniqueConstraint(fields=["data_source", "normalized_handle"], condition=models.Q(normalized_handle__isnull=False), name="uq_account_source_handle"),
            models.CheckConstraint(condition=~models.Q(external_identifier="") & ~models.Q(normalized_identifier=""), name="ck_account_identity_nonempty"),
            models.CheckConstraint(condition=models.Q(identifier_kind__in=["provider_id", "namespace"]), name="ck_account_identifier_kind"),
            models.CheckConstraint(condition=models.Q(account_kind__in=["organization", "individual", "channel", "unknown"]), name="ck_account_kind"),
            models.CheckConstraint(condition=(models.Q(data_source="x", author_id=models.F("external_identifier"), author_id__isnull=False) | (~models.Q(data_source="x") & models.Q(author_id__isnull=True))), name="ck_account_native_x_id"),
        ]

    def __str__(self) -> str:
        return f"@{self.handle}"





    @classmethod
    def apply_observation(
        cls,
        *,
        author_id: str,
        observed_author_id: str,
        source: Literal["post", "list", "seed", "user_about"],
        observed_at: datetime,
        candidates: dict[str, Any],
        present_fields: set[str],
        expected_handle: str | None = None,
    ) -> AccountObservationOutcome:
        """Apply the valid subset of one explicitly-present Account snapshot."""
        target_id = str(author_id).strip()
        observed_id = str(observed_author_id).strip()
        if not target_id or target_id != observed_id:
            return AccountObservationOutcome(
                account=None,
                created=False,
                applied_fields=(),
                unchanged_fields=(),
                rejected_fields={"author_id": "identity_mismatch"},
                identity_rejected=True,
            )
        if source not in _WRITER_FIELDS:
            raise ValueError(f"unsupported Account observation source: {source}")
        if not isinstance(observed_at, datetime) or timezone.is_naive(observed_at):
            raise ValueError("observed_at must be a timezone-aware datetime")

        rejected: dict[str, str] = {}
        applied: list[str] = []
        unchanged: list[str] = []
        allowed = _WRITER_FIELDS[source]
        supplied = set(present_fields)
        for field_name in supplied:
            if field_name not in candidates:
                rejected[field_name] = "missing_candidate"
            elif field_name not in allowed:
                rejected[field_name] = "writer_not_allowed"

        if expected_handle is not None and source != "user_about":
            raise ValueError("expected_handle is supported only for User About")
        if expected_handle is not None and (
            not isinstance(expected_handle, str)
            or not expected_handle
            or expected_handle != expected_handle.strip()
        ):
            raise ValueError("expected_handle must be a nonblank trimmed string")

        with transaction.atomic():
            if expected_handle is None:
                account, created = cls.x.select_for_update().get_or_create(
                    author_id=target_id
                )
            else:
                account = (
                    cls.x.select_for_update()
                    .filter(author_id=target_id)
                    .first()
                )
                if (
                    account is None
                    or not account.handle
                    or account.handle.casefold() != expected_handle.casefold()
                ):
                    return AccountObservationOutcome(
                        account=None,
                        created=False,
                        applied_fields=(),
                        unchanged_fields=(),
                        rejected_fields={"handle": "identity_mismatch"},
                        identity_rejected=True,
                    )
                created = False

            accepted: dict[str, Any] = {}
            for group in (_AFFILIATE_LABEL_FIELDS, _IDENTITY_LABEL_FIELDS):
                group_present = supplied & group
                if not group_present:
                    continue
                if not group <= allowed:
                    for field_name in group_present:
                        rejected[field_name] = "writer_not_allowed"
                    continue
                if group_present != group:
                    for field_name in group_present:
                        rejected[field_name] = "incomplete_label_group"
                    continue
                if any(field_name in rejected for field_name in group):
                    for field_name in group:
                        rejected.setdefault(field_name, "missing_candidate")
                    continue
                group_values: dict[str, Any] = {}
                group_errors: dict[str, str] = {}
                for field_name in group:
                    validated, error = _validate_account_field(
                        field_name,
                        candidates[field_name],
                        observed_at=observed_at,
                    )
                    if error:
                        group_errors[field_name] = error
                    else:
                        group_values[field_name] = validated
                if group_errors:
                    reason = next(iter(group_errors.values()))
                    for field_name in group:
                        rejected[field_name] = reason
                else:
                    accepted.update(group_values)

            grouped = (
                _AFFILIATE_LABEL_FIELDS
                | _IDENTITY_LABEL_FIELDS
            )
            for field_name in supplied - grouped:
                if field_name in rejected:
                    continue
                validated, error = _validate_account_field(
                    field_name,
                    candidates[field_name],
                    observed_at=observed_at,
                )
                if error:
                    rejected[field_name] = error
                    continue
                if validated is None and field_name != "account_based_in":
                    unchanged.append(field_name)
                    continue
                if field_name == "created_at" and account.created_at is not None:
                    if account.created_at == validated:
                        unchanged.append(field_name)
                    else:
                        rejected[field_name] = "conflict"
                    continue
                if (
                    field_name == "handle"
                    and account.handle != validated
                    and cls.x.filter(normalized_handle=validated.lstrip("@").lower())
                    .exclude(author_id=target_id)
                    .exists()
                ):
                    rejected[field_name] = "conflict"
                    continue
                accepted[field_name] = validated

            from core.geolocation_evidence import source_evidence, write_source_evidence

            source_writes = []
            update_fields: set[str] = set()
            for field_name, value in accepted.items():
                if field_name in {"location", "account_based_in"}:
                    if field_name == "location":
                        owner, column = account, "reported_profile_location"
                    else:
                        owner, _ = XAccountDetail.objects.get_or_create(account=account)
                        column = "reported_based_in"
                    if getattr(source_evidence(owner), column) == value:
                        unchanged.append(field_name)
                    else:
                        source_writes.append((owner, column, value))
                        applied.append(field_name)
                    continue
                storage_attribute = field_name
                model_field = field_name
                from core.account_vocabulary import X_FIELDS
                from core.source_vocabulary import reference_id
                if field_name in X_FIELDS:
                    storage_attribute = model_field = field_name + "_id"
                    value = reference_id(X_FIELDS[field_name], "x", value)
                if getattr(account, storage_attribute) == value:
                    unchanged.append(field_name)
                else:
                    setattr(account, storage_attribute, value)
                    applied.append(field_name)
                    update_fields.add(model_field)

            if (
                source == "post"
                and "followers_count" in supplied
                and "followers_count" not in rejected
                and candidates.get("followers_count") is not None
                and account.followers_fetched_at != observed_at
            ):
                account.followers_fetched_at = observed_at
                applied.append("followers_fetched_at")
                update_fields.add("followers_fetched_at")

            if source_writes:
                update_fields.add("last_seen_at")
            if update_fields:
                try:
                    with transaction.atomic():
                        account.save(
                            update_fields=[*sorted(update_fields), "last_seen_at"]
                        )
                except IntegrityError:
                    if "handle" not in update_fields:
                        raise
                    rejected["handle"] = "conflict"
                    applied = [field for field in applied if field != "handle"]
                    update_fields.remove("handle")
                    account.refresh_from_db()
                    for field_name, value in accepted.items():
                        model_field = field_name
                        if model_field not in update_fields:
                            continue
                        setattr(
                            account,
                            field_name,
                            value,
                        )
                    if "followers_fetched_at" in update_fields:
                        account.followers_fetched_at = observed_at
                    if update_fields:
                        account.save(
                            update_fields=[*sorted(update_fields), "last_seen_at"]
                        )

            for owner, column, value in source_writes:
                write_source_evidence(owner, **{column: value})
            if source_writes:
                account.refresh_from_db(fields=["profile_location", "based_in_location"])

        return AccountObservationOutcome(
            account=account,
            created=created,
            applied_fields=tuple(sorted(set(applied))),
            unchanged_fields=tuple(sorted(set(unchanged))),
            rejected_fields=rejected,
        )


# Payload/profile callers retain their established field names; ORM queries use
# x_details explicitly. These properties create no columns or history records.
for _detail_name in X_DETAIL_FIELDS:
    setattr(Account, _detail_name, _x_detail_property(_detail_name))


class TwitterListMembership(models.Model):
    """Durable membership snapshot keyed by Twitter list and account."""

    list_id = models.BigIntegerField()
    native_account_id = models.TextField(db_column="author_id", null=True, editable=False)
    account = models.ForeignKey(
        Account,
        on_delete=models.CASCADE,
        related_name="twitter_list_memberships",
        db_column="account_key",
        to_field="account_key",
    )
    active = models.BooleanField(default=True)
    first_seen_at = models.DateTimeField(default=timezone.now)
    last_seen_at = models.DateTimeField(default=timezone.now)
    last_complete_reconciliation_at = models.DateTimeField(blank=True, null=True)
    source = models.CharField(max_length=32)
    source_run_id = models.CharField(max_length=128, blank=True, default="")

    class Meta:
        db_table = "twitter_list_memberships"
        constraints = [
            models.UniqueConstraint(
                fields=["list_id", "account"],
                name="uq_twitter_list_membership",
            ),
            models.CheckConstraint(
                condition=models.Q(last_seen_at__gte=models.F("first_seen_at")),
                name="ck_tlm_seen_order",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(last_complete_reconciliation_at__isnull=True)
                    | models.Q(
                        last_complete_reconciliation_at__gte=models.F(
                            "first_seen_at"
                        )
                    )
                ),
                name="ck_tlm_reconciled_order",
            ),
        ]
        indexes = [
            models.Index(
                fields=["list_id", "active"], name="idx_tlm_list_active"
            ),
        ]


class TwitterListSyncState(models.Model):
    """Completion marker kept separately so even empty lists are rate-limited."""

    list_id = models.BigIntegerField(primary_key=True)
    snapshot_id = models.CharField(max_length=128)
    last_complete_at = models.DateTimeField()

    class Meta:
        db_table = "twitter_list_sync_state"


# ============================================================================
# Posts
# ============================================================================


_EACH_FACTS_SHORT_POST = models.Q(
    LessThanOrEqual(models.Func("tweet_id", function="octet_length", output_field=models.IntegerField()), models.Value(256)),
    LessThanOrEqual(Coalesce(models.Func("lang_detected", function="octet_length", output_field=models.IntegerField()), models.Value(0)), models.Value(256)),
    LessThanOrEqual(Coalesce(models.Func("lang", function="octet_length", output_field=models.IntegerField()), models.Value(0)), models.Value(256)),
)


class Post(models.Model):
    tweet_id = models.TextField(primary_key=True)
    author_handle = models.CharField(
        max_length=64,
        db_collation="case_insensitive",
        blank=True,
        null=True,
    )
    native_author_id = models.TextField(db_column="author_id", null=True, editable=False)
    author = models.ForeignKey(
        Account,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="posts",
        db_column="author_account_key",
        to_field="account_key",
    )
    text = models.TextField(blank=True, null=True)
    lang = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(blank=True, null=True)
    fetched_at = models.DateTimeField(auto_now_add=True)
    like_count = models.IntegerField(blank=True, null=True)
    retweet_count = models.IntegerField(blank=True, null=True)
    reply_count = models.IntegerField(blank=True, null=True)
    quote_count = models.IntegerField(blank=True, null=True)
    in_reply_to_user_id = models.TextField(blank=True, null=True)
    # Self-referential FK to the inner quoted/retweeted tweet (Policy A:
    # NULL if the parent tweet was never harvested).
    quoted_status_id = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="quoted_by",
        db_column="quoted_status_id",
        db_constraint=True,
    )
    conversation_id = models.TextField(blank=True, null=True)
    entities = models.JSONField(blank=True, null=True)
    source_query_id = models.TextField(blank=True, null=True)
    headline = models.TextField(blank=True, null=True)
    headline_source = models.TextField(blank=True, null=True)
    text_en = models.TextField(blank=True, null=True)
    text_zh_cn = models.TextField(blank=True, null=True)
    commentary_en = models.TextField(blank=True, null=True)
    commentary_zh_cn = models.TextField(blank=True, null=True)
    lang_detected = models.TextField(blank=True, null=True)
    quoted_text = models.TextField(blank=True, null=True)
    last_quote_count_seen = models.IntegerField(blank=True, null=True)
    last_quote_fetched_at = models.DateTimeField(blank=True, null=True)
    # One-shot metrics re-fetch stamp (plan 2026-08-10-002).
    metrics_refreshed_at = models.DateTimeField(blank=True, null=True)
    created_at_epoch = models.BigIntegerField(blank=True, null=True)

    # --- § 1.2 TwitterAPI top-level tweet fields ---
    created_at_raw = models.TextField(blank=True, null=True)
    bookmark_count = models.IntegerField(blank=True, null=True)
    is_reply = models.BooleanField(blank=True, null=True)
    is_retweet = models.BooleanField(blank=True, null=True)
    is_quote = models.BooleanField(blank=True, null=True)
    in_reply_to_id = models.TextField(blank=True, null=True)
    in_reply_to_username = models.TextField(blank=True, null=True)
    tweet_type = models.TextField(blank=True, null=True)
    tweet_url = models.TextField(blank=True, null=True)
    tweet_twitter_url = models.TextField(blank=True, null=True)
    card = models.JSONField(blank=True, null=True)
    place = models.JSONField(blank=True, null=True)
    client_source = models.TextField(blank=True, null=True)
    view_count = models.IntegerField(blank=True, null=True)
    article = models.JSONField(blank=True, null=True)
    is_limited_reply = models.BooleanField(blank=True, null=True)
    community_info = models.JSONField(blank=True, null=True)
    display_text_range = models.JSONField(blank=True, null=True)
    extended_entities = models.JSONField(blank=True, null=True)
    quoted_author_handle = models.TextField(blank=True, null=True)

    # --- § 1.3 TwitterAPI author fields (snapshot at fetch time) ---
    author_name = models.TextField(blank=True, null=True)
    author_followers_count = models.IntegerField(blank=True, null=True)
    author_following_count = models.IntegerField(blank=True, null=True)
    author_verified = models.BooleanField(blank=True, null=True)
    author_is_blue_verified = models.BooleanField(blank=True, null=True)
    author_verified_type = models.ForeignKey(AccountVerificationType, blank=True, null=True, on_delete=models.PROTECT, related_name="+")
    author_is_translator = models.BooleanField(blank=True, null=True)
    author_is_automated = models.BooleanField(blank=True, null=True)
    author_automated_by = models.TextField(blank=True, null=True)
    author_description = models.TextField(blank=True, null=True)
    author_geolocation = models.ForeignKey(
        Geolocation, on_delete=models.PROTECT,
        related_name="author_posts", blank=True, null=True,
    )
    author_media_count = models.IntegerField(blank=True, null=True)
    author_statuses_count = models.IntegerField(blank=True, null=True)
    author_favourites_count = models.IntegerField(blank=True, null=True)
    author_fast_followers_count = models.IntegerField(blank=True, null=True)
    author_can_dm = models.BooleanField(blank=True, null=True)
    author_can_media_tag = models.BooleanField(blank=True, null=True)
    author_profile_picture = models.TextField(blank=True, null=True)
    author_profile_bio = models.JSONField(blank=True, null=True)
    author_cover_picture = models.TextField(blank=True, null=True)
    author_pinned_tweet_ids = models.JSONField(blank=True, null=True)
    author_affiliates_highlighted_label = models.JSONField(blank=True, null=True)
    author_withheld_in_countries = models.JSONField(blank=True, null=True)
    author_possibly_sensitive = models.BooleanField(blank=True, null=True)
    author_has_custom_timelines = models.BooleanField(blank=True, null=True)
    author_entities = models.JSONField(blank=True, null=True)
    author_twitter_url = models.TextField(blank=True, null=True)
    author_type = models.TextField(blank=True, null=True)
    author_url = models.TextField(blank=True, null=True)
    author_created_at_raw = models.TextField(blank=True, null=True)
    author_status = models.TextField(blank=True, null=True)

    class Meta:
        db_table = "posts"
        indexes = [
            GinIndex(
                OpClass(Upper("text"), name="gin_trgm_ops"),
                OpClass(Upper("quoted_text"), name="gin_trgm_ops"),
                name="idx_posts_editorial_context",
            ),
            models.Index(fields=["author"], name="idx_posts_author_id"),
            models.Index(
                models.F("fetched_at").desc(), Collate("tweet_id", "C"),
                name="idx_posts_fetched_id_c",
            ),
            models.Index(
                fields=["fetched_at", "tweet_id"],
                name="idx_posts_fetched_at_tweet_id",
            ),
            models.Index(fields=["created_at"], name="idx_posts_created_at"),
            models.Index(
                fields=["created_at"],
                name="idx_posts_created_cover",
                include=["tweet_id", "author"],
            ),
            models.Index(
                fields=["created_at"],
                name="idx_posts_each_facts_cover",
                include=["tweet_id", "lang_detected", "lang", "author"],
                condition=_EACH_FACTS_SHORT_POST,
            ),
            models.Index(
                fields=["created_at"],
                name="idx_posts_each_facts_wide",
                condition=~_EACH_FACTS_SHORT_POST,
            ),
            models.Index(fields=["lang"], name="idx_posts_lang"),
            models.Index(fields=["lang_detected"], name="idx_posts_lang_detected"),
            models.Index(fields=["source_query_id"], name="idx_posts_source_query_id"),
            models.Index(
                fields=["created_at_epoch"], name="idx_posts_created_at_epoch"
            ),
            models.Index(
                fields=["in_reply_to_id"],
                name="idx_posts_in_reply_to_id",
                condition=models.Q(in_reply_to_id__isnull=False),
            ),
        ]
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return self.tweet_id


class ProductReleaseDetectionState(models.Model):
    """One reusable detector request; requested_at is a monotonic queue generation."""

    post = models.OneToOneField(
        Post, on_delete=models.CASCADE, primary_key=True, related_name="release_detection_state",
        db_column="post_id", to_field="tweet_id",
    )
    requested_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    retry_at = models.DateTimeField(null=True, blank=True)
    error_code = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        db_table = "product_release_detection_states"
        indexes = [
            models.Index(
                fields=["requested_at", "post"], name="idx_release_detection_due",
                condition=models.Q(completed_at__isnull=True) | models.Q(completed_at__lt=models.F("requested_at")),
            ),
            models.Index(
                fields=["requested_at", "post"],
                include=["retry_at"],
                name="idx_rel_detect_active_due",
                condition=(
                    (models.Q(completed_at__isnull=True) | models.Q(completed_at__lt=models.F("requested_at")))
                    & models.Q(attempts__lt=3)
                ),
            ),
        ]
        constraints = [
            models.CheckConstraint(condition=models.Q(attempts__lte=3), name="ck_release_detection_attempts"),
            models.CheckConstraint(
                condition=models.Q(completed_at__isnull=True) | models.Q(completed_at__lte=models.F("requested_at")),
                name="ck_release_detection_clock",
            ),
        ]


class PostEnrichmentState(models.Model):
    """Payload-free, replayable translation and classification state."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"

    post = models.OneToOneField(
        Post,
        on_delete=models.CASCADE,
        related_name="enrichment_state",
        db_column="post_id",
        to_field="tweet_id",
        primary_key=True,
    )
    source_collection_job = models.ForeignKey(
        "CollectionJob", null=True, blank=True, on_delete=models.PROTECT,
        related_name="enrichment_states",
    )
    translation_status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.PENDING
    )
    translation_requested = models.BooleanField(default=False, db_default=False)
    translation_attempts = models.PositiveSmallIntegerField(default=0)
    translation_first_attempt_at = models.DateTimeField(blank=True, null=True)
    translation_last_attempt_at = models.DateTimeField(blank=True, null=True)
    translation_next_attempt_at = models.DateTimeField(blank=True, null=True)
    translation_error_code = models.CharField(max_length=128, blank=True, default="")
    translation_diagnostics = models.JSONField(default=dict, db_default={})
    classification_status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.PENDING
    )
    classification_attempts = models.PositiveSmallIntegerField(default=0)
    classification_first_attempt_at = models.DateTimeField(blank=True, null=True)
    classification_last_attempt_at = models.DateTimeField(blank=True, null=True)
    classification_next_attempt_at = models.DateTimeField(blank=True, null=True)
    classification_error_code = models.CharField(
        max_length=128, blank=True, default=""
    )
    claim_owner = models.CharField(max_length=128, blank=True, default="")
    claim_run_id = models.CharField(max_length=128, blank=True, default="")
    claimed_at = models.DateTimeField(blank=True, null=True)
    claim_expires_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "post_enrichment_states"
        indexes = [
            models.Index(
                fields=["translation_status", "translation_next_attempt_at"],
                name="idx_pes_translation_due",
            ),
            models.Index(
                fields=["classification_status", "classification_next_attempt_at"],
                name="idx_pes_classify_due",
            ),
            models.Index(fields=["claim_expires_at"], name="idx_pes_claim_expiry"),
        ]


class EnrichmentBudgetWindow(models.Model):
    """One explicitly provisioned spending allowance shared by enrichment writers."""

    class Kind(models.TextChoices):
        PILOT = "pilot", "Pilot"
        SCHEDULED = "scheduled", "Scheduled"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    enrichment_window_kind = models.CharField(max_length=16, choices=Kind.choices)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    request_limit = models.PositiveIntegerField()
    usd_limit = models.DecimalField(max_digits=12, decimal_places=6)
    reserved_requests = models.PositiveIntegerField(default=0)
    reserved_usd = models.DecimalField(max_digits=12, decimal_places=6, default=0)
    config_fingerprint = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "enrichment_budget_windows"
        constraints = [
            models.CheckConstraint(condition=models.Q(config_fingerprint__regex=r"^[0-9a-f]{64}$"), name="ck_enrich_budget_fingerprint"),
            models.UniqueConstraint(fields=["enrichment_window_kind", "starts_at"], name="uq_enrich_budget_start"),
            models.CheckConstraint(condition=models.Q(enrichment_window_kind__in=["pilot", "scheduled"]), name="ck_enrich_budget_window_kind"),
            models.CheckConstraint(condition=models.Q(ends_at__gt=models.F("starts_at")), name="ck_enrich_budget_interval"),
            models.CheckConstraint(condition=models.Q(request_limit__gt=0, usd_limit__gt=0), name="ck_enrich_budget_positive"),
            models.CheckConstraint(condition=models.Q(reserved_requests__lte=models.F("request_limit")), name="ck_enrich_budget_requests"),
            models.CheckConstraint(condition=models.Q(reserved_usd__gte=0, reserved_usd__lte=models.F("usd_limit")), name="ck_enrich_budget_usd"),
        ]


class PostTranslationArtifact(models.Model):
    """One versioned literal-translation lifecycle for a post body."""

    class State(models.TextChoices):
        GENERATING = "generating", "Generating"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"

    post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        related_name="translation_artifacts",
        db_column="post_id",
        to_field="tweet_id",
    )
    source_content_fingerprint = models.CharField(max_length=64)
    source_language = models.CharField(max_length=16)
    prompt_version = models.CharField(max_length=64)
    model = models.CharField(max_length=128)
    provider_role = models.CharField(max_length=64)
    state = models.CharField(max_length=16, choices=State.choices)
    attempts = models.PositiveSmallIntegerField(default=1)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    latency_ms = models.PositiveIntegerField(blank=True, null=True)
    error_code = models.CharField(max_length=128, blank=True, default="")
    is_current = models.BooleanField(default=False)
    started_at = models.DateTimeField()
    completed_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "post_translation_artifacts"
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "post",
                    "source_content_fingerprint",
                    "source_language",
                    "prompt_version",
                    "model",
                    "provider_role",
                ],
                name="uq_post_translation_identity",
            ),
            models.UniqueConstraint(
                fields=["post"],
                condition=models.Q(is_current=True),
                name="uq_post_translation_current",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        state="generating",
                        completed_at__isnull=True,
                        is_current=False,
                    )
                    | models.Q(
                        state="succeeded",
                        completed_at__isnull=False,
                        error_code="",
                    )
                    | models.Q(
                        state="failed",
                        completed_at__isnull=False,
                        is_current=False,
                        error_code__gt="",
                    )
                ),
                name="ck_post_translation_state",
            ),
        ]
        indexes = [
            models.Index(
                fields=["post", "-created_at"], name="idx_post_translation_post"
            ),
            models.Index(fields=["state", "updated_at"], name="idx_post_translation_state"),
        ]


class PostTranslationText(models.Model):
    artifact = models.ForeignKey(
        PostTranslationArtifact,
        on_delete=models.CASCADE,
        related_name="texts",
    )
    locale = models.CharField(max_length=8)
    text = models.TextField()
    is_source = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "post_translation_texts"
        constraints = [
            models.UniqueConstraint(
                fields=["artifact", "locale"], name="uq_post_translation_locale"
            ),
            models.CheckConstraint(
                condition=models.Q(locale__in=["en", "zh-cn", "ja"]),
                name="ck_post_translation_locale",
            ),
            models.CheckConstraint(
                condition=~models.Q(text=""), name="ck_post_translation_text"
            ),
        ]


class PostTranslationChunk(models.Model):
    """A validated locale slice retained across literal-translation attempts."""

    post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        related_name="translation_chunks",
        db_column="post_id",
        to_field="tweet_id",
    )
    source_content_fingerprint = models.CharField(max_length=64)
    source_chunk_fingerprint = models.CharField(max_length=64)
    source_language = models.CharField(max_length=16)
    prompt_version = models.CharField(max_length=64)
    model = models.CharField(max_length=128)
    target_language = models.CharField(max_length=8)
    chunk_index = models.PositiveSmallIntegerField()
    translated_text = models.TextField()
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "post_translation_chunks"
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "post", "source_content_fingerprint", "source_language",
                    "prompt_version", "model", "target_language", "chunk_index",
                ],
                name="uq_post_translation_chunk_identity",
            ),
            models.CheckConstraint(
                condition=models.Q(target_language__in=["en", "zh-Hans", "ja"]),
                name="ck_post_translation_chunk_target",
            ),
            models.CheckConstraint(
                condition=~models.Q(translated_text=""),
                name="ck_post_translation_chunk_text",
            ),
        ]



class PostSynthesisArtifact(models.Model):
    """One versioned locale-complete analyst synthesis for a post context."""

    class State(models.TextChoices):
        GENERATING = "generating", "Generating"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"

    post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        related_name="synthesis_artifacts",
        db_column="post_id",
        to_field="tweet_id",
    )
    input_context_fingerprint = models.CharField(max_length=64)
    prompt_version = models.CharField(max_length=64)
    model = models.CharField(max_length=128)
    provider_role = models.CharField(max_length=64)
    output_schema_version = models.PositiveSmallIntegerField(default=1)
    state = models.CharField(max_length=16, choices=State.choices)
    attempts = models.PositiveSmallIntegerField(default=1)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    latency_ms = models.PositiveIntegerField(blank=True, null=True)
    error_code = models.CharField(max_length=128, blank=True, default="")
    evidence_provenance = models.JSONField(default=list, db_default=[])
    review_state = models.CharField(max_length=32, blank=True, default="")
    is_current = models.BooleanField(default=False)
    started_at = models.DateTimeField()
    completed_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "post_synthesis_artifacts"
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "post",
                    "input_context_fingerprint",
                    "prompt_version",
                    "model",
                    "provider_role",
                    "output_schema_version",
                ],
                name="uq_post_synthesis_identity",
            ),
            models.UniqueConstraint(
                fields=["post"],
                condition=models.Q(is_current=True),
                name="uq_post_synthesis_current",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        state="generating",
                        completed_at__isnull=True,
                        is_current=False,
                    )
                    | models.Q(
                        state="succeeded",
                        completed_at__isnull=False,
                        error_code="",
                    )
                    | models.Q(
                        state="failed",
                        completed_at__isnull=False,
                        is_current=False,
                        error_code__gt="",
                    )
                ),
                name="ck_post_synthesis_state",
            ),
        ]
        indexes = [
            models.Index(
                fields=["post", "-created_at"], name="idx_post_synthesis_post"
            ),
            models.Index(fields=["state", "updated_at"], name="idx_post_synthesis_state"),
        ]


class PostSynthesisText(models.Model):
    artifact = models.ForeignKey(
        PostSynthesisArtifact,
        on_delete=models.CASCADE,
        related_name="texts",
    )
    locale = models.CharField(max_length=8)
    text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "post_synthesis_texts"
        constraints = [
            models.UniqueConstraint(
                fields=["artifact", "locale"], name="uq_post_synthesis_locale"
            ),
            models.CheckConstraint(
                condition=models.Q(locale__in=["en", "zh-cn", "ja"]),
                name="ck_post_synthesis_locale",
            ),
            models.CheckConstraint(
                condition=~models.Q(text=""), name="ck_post_synthesis_text"
            ),
        ]


class PostSynthesisDemand(models.Model):
    """PostgreSQL-backed, coalesced synthesis work request."""

    class Reason(models.TextChoices):
        PREWARM = "prewarm", "Prewarm"
        LOOKAHEAD = "lookahead", "Lookahead"
        VISIBLE = "visible", "Visible"
        EXPANDED = "expanded", "Expanded"
        OPERATOR = "operator", "Operator"

    class State(models.TextChoices):
        PENDING = "pending", "Pending"
        PROCESSING = "processing", "Processing"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        related_name="synthesis_demands",
        db_column="post_id",
        to_field="tweet_id",
    )
    input_context_fingerprint = models.CharField(max_length=64)
    prompt_version = models.CharField(max_length=64)
    model = models.CharField(max_length=128)
    output_schema_version = models.PositiveSmallIntegerField(default=1)
    reason = models.CharField(max_length=16, choices=Reason.choices)
    priority = models.PositiveSmallIntegerField()
    request_count = models.PositiveIntegerField(default=1)
    first_requested_at = models.DateTimeField()
    last_requested_at = models.DateTimeField()
    not_before = models.DateTimeField()
    expires_at = models.DateTimeField(blank=True, null=True)
    state = models.CharField(
        max_length=16, choices=State.choices, default=State.PENDING
    )
    lease_owner = models.CharField(max_length=128, blank=True, default="")
    lease_expires_at = models.DateTimeField(blank=True, null=True)
    lease_fence = models.PositiveIntegerField(default=0)
    attempts = models.PositiveSmallIntegerField(default=0)
    last_error = models.CharField(max_length=128, blank=True, default="")
    artifact = models.ForeignKey(
        PostSynthesisArtifact,
        on_delete=models.SET_NULL,
        related_name="demands",
        blank=True,
        null=True,
    )
    budget = models.ForeignKey(
        "PostSynthesisDailyBudget",
        on_delete=models.PROTECT,
        related_name="demands",
        blank=True,
        null=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "post_synthesis_demands"
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "post",
                    "input_context_fingerprint",
                    "prompt_version",
                    "model",
                    "output_schema_version",
                ],
                name="uq_post_synthesis_demand_identity",
            ),
            models.CheckConstraint(
                condition=models.Q(priority__gte=1, priority__lte=100),
                name="ck_post_synth_demand_priority",
            ),
            models.CheckConstraint(
                condition=models.Q(last_requested_at__gte=models.F("first_requested_at")),
                name="ck_post_synth_request_order",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        state="processing",
                        lease_owner__gt="",
                        lease_fence__gt=0,
                        lease_expires_at__isnull=False,
                    )
                    | (
                        ~models.Q(state="processing")
                        & models.Q(
                            lease_owner="",
                            lease_expires_at__isnull=True,
                        )
                    )
                ),
                name="ck_post_synth_demand_lease",
            ),
        ]
        indexes = [
            models.Index(
                fields=["state", "not_before", "-priority"],
                name="idx_post_synth_demand_due",
            ),
            models.Index(
                fields=["lease_expires_at"], name="idx_post_synth_lease_expiry"
            ),
        ]


class PostSynthesisDailyBudget(models.Model):
    """Per-day synthesis request and token usage accounting."""

    usage_date = models.DateField()
    control_revision = models.CharField(max_length=64)
    provider = models.CharField(max_length=32)
    model = models.CharField(max_length=128)
    reserved_requests = models.PositiveIntegerField(default=0)
    reserved_input_tokens = models.PositiveBigIntegerField(default=0)
    reserved_output_tokens = models.PositiveBigIntegerField(default=0)
    observed_input_tokens = models.PositiveBigIntegerField(default=0)
    observed_output_tokens = models.PositiveBigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "post_synthesis_daily_budgets"
        constraints = [
            models.UniqueConstraint(
                fields=["usage_date", "control_revision", "provider", "model"],
                name="uq_post_synth_daily_budget",
            )
        ]


class PostSynthesisRateLimitBucket(models.Model):
    """Cross-process request throttle without storing a user ID or IP address."""

    bucket_start = models.DateTimeField()
    scope_hash = models.CharField(max_length=64)
    count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "post_synthesis_rate_limit_buckets"
        constraints = [
            models.UniqueConstraint(
                fields=["bucket_start", "scope_hash"],
                name="uq_post_synth_rate_bucket",
            )
        ]
        indexes = [
            models.Index(
                fields=["bucket_start"], name="idx_psynth_rate_time"
            )
        ]


# ============================================================================
# Edges / junctions
# ============================================================================


class BrandCompany(models.Model):
    pk = models.CompositePrimaryKey("brand", "company")
    brand = models.ForeignKey(
        Brand,
        on_delete=models.CASCADE,
        related_name="companies",
        db_column="brand_id",
        to_field="nickname",
    )
    company = models.ForeignKey(
        Company,
        on_delete=models.CASCADE,
        related_name="brands",
        db_column="company_id",
        to_field="nickname",
    )
    ownership_pct = models.FloatField(default=1.0)

    class Meta:
        db_table = "brands_companies"


class PublisherLinkQuerySet(models.QuerySet):
    """Keep set-based changes to official publisher evidence visible to its reader."""

    def update(self, **fields):
        material = {"role", "role_id", "ownership_confirmed"}.intersection(fields)
        if not material:
            return super().update(**fields)
        from core.smart_connector import schedule_publisher_accounts

        with transaction.atomic(using=self.db):
            # Lock the evidence before comparing it. bulk_update supplies CASE
            # expressions here; compare the actual new values after the write.
            columns = sorted(material)
            locked = self.order_by("pk").select_for_update(of=("self",))
            keys = self.model._meta.pk.field_names
            before = {row[:2]: row[2:] for row in locked.values_list(*keys, *columns).iterator()}
            affected = super().update(**fields)
            changed = set()
            keys = list(before)
            for index in range(0, len(keys), 500):
                rows = self.model.objects.using(self.db).filter(pk__in=keys[index:index + 500])
                for pk, *values in rows.values_list("pk", *columns):
                    if before[pk] != tuple(values):
                        changed.add(pk[1])
            schedule_publisher_accounts(changed)
            return affected


class PublisherLink(models.Model):
    class Meta:
        abstract = True

    def save(self, force_insert=False, force_update=False, using=None, update_fields=None):
        using = using or router.db_for_write(type(self), instance=self)
        options = {
            "force_insert": force_insert, "force_update": force_update, "using": using, "update_fields": update_fields,
        }
        columns = ["role_id"]
        if isinstance(self, CompanyAccount):
            columns.append("ownership_confirmed")
        if update_fields is not None and not set(update_fields).intersection(["role", *columns]):
            return super().save(**options)
        from core.smart_connector import schedule_publisher_accounts

        # Compare actual stored values, including partial saves and database
        # expressions, while holding the same row lock as the evidence write.
        with transaction.atomic(using=using):
            row = type(self).objects.using(using).filter(pk=self.pk)
            before = row.select_for_update().values_list(*columns).first()
            result = super().save(**options)
            if before != row.values_list(*columns).get():
                schedule_publisher_accounts([self.account_id])
            return result


class BrandAccount(PublisherLink):
    objects = PublisherLinkQuerySet.as_manager()
    pk = models.CompositePrimaryKey("brand", "account")
    brand = models.ForeignKey(
        Brand,
        on_delete=models.CASCADE,
        related_name="accounts",
        db_column="brand_id",
        to_field="nickname",
    )
    native_account_id = models.TextField(db_column="accounts_id", null=True, editable=False)
    account = models.ForeignKey(
        Account,
        on_delete=models.CASCADE,
        related_name="brands",
        db_column="account_key",
        to_field="account_key",
    )
    role = models.ForeignKey(
        Role,
        on_delete=models.PROTECT,
        related_name="+",
        db_column="role_id",
        to_field="key",
    )
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "brands_accounts"
        indexes = [
            models.Index(fields=["role"], name="idx_brands_accounts_role_id"),
        ]


class CompanyAccount(PublisherLink):
    objects = PublisherLinkQuerySet.as_manager()
    pk = models.CompositePrimaryKey("company", "account")
    company = models.ForeignKey(
        Company,
        on_delete=models.CASCADE,
        related_name="accounts",
        db_column="company_id",
        to_field="nickname",
    )
    native_account_id = models.TextField(db_column="author_id", null=True, editable=False)
    account = models.ForeignKey(
        Account,
        on_delete=models.CASCADE,
        related_name="companies",
        db_column="account_key",
        to_field="account_key",
    )
    role = models.ForeignKey(
        Role,
        on_delete=models.PROTECT,
        related_name="+",
        db_column="role_id",
        to_field="key",
    )
    ownership_confirmed = models.BooleanField(null=True, default=None)
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "companies_accounts"
        indexes = [
            models.Index(fields=["role"], name="idx_companies_accounts_role_id"),
        ]


class PostBrand(models.Model):
    pk = models.CompositePrimaryKey("post", "brand")
    post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        related_name="brands",
        db_column="post_id",
        to_field="tweet_id",
    )
    brand = models.ForeignKey(
        Brand,
        on_delete=models.CASCADE,
        related_name="posts",
        db_column="brand_id",
        to_field="nickname",
    )
    weight = models.FloatField(default=1.0)

    class Meta:
        db_table = "posts_brands"
        indexes = [
            models.Index(fields=["brand"], name="idx_posts_brands_brand_id"),
        ]


class PostBrandMention(models.Model):
    pk = models.CompositePrimaryKey("post", "brand", "source")
    post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        related_name="mentions",
        db_column="post_id",
        to_field="tweet_id",
    )
    brand = models.ForeignKey(
        Brand,
        on_delete=models.PROTECT,
        related_name="+",
        db_column="brand_id",
        to_field="nickname",
    )
    source = models.TextField()
    raw_token = models.TextField(blank=True, null=True)
    mentioned_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "posts_brands_mentions"
        indexes = [
            models.Index(
                fields=["brand"], name="idx_post_brand_mention_brand"
            ),
        ]


class PostBrandSignal(models.Model):
    pk = models.CompositePrimaryKey("post", "brand", "post_type")
    post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        related_name="signals",
        db_column="post_id",
        to_field="tweet_id",
    )
    brand = models.ForeignKey(
        Brand,
        on_delete=models.PROTECT,
        related_name="+",
        db_column="brand_id",
        to_field="nickname",
    )
    post_type = models.ForeignKey(
        PostTypeKey,
        on_delete=models.PROTECT,
        related_name="+",
        db_column="post_type_key",
        to_field="key",
    )
    sentiment = models.ForeignKey(
        SentimentKey,
        on_delete=models.PROTECT,
        related_name="+",
        db_column="sentiment",
        to_field="key",
    )

    class Meta:
        db_table = "posts_brands_signals"
        indexes = [
            models.Index(
                fields=["brand", "post_type"],
                name="idx_pb_sig_b_p_type",
            ),
            models.Index(
                fields=["brand", "sentiment"],
                name="idx_pb_sig_b_sent",
            ),
        ]


class PostBrandClassificationState(models.Model):
    """Current Stage 1 classification identity and scalar judgments."""

    class Outcome(models.TextChoices):
        CLASSIFIED = "classified", "Classified"
        CONTEXT_MISSING = "context_missing", "Context missing"

    pk = models.CompositePrimaryKey("post", "brand")
    post = models.ForeignKey(
        Post, on_delete=models.CASCADE, related_name="classification_states",
        db_column="post_id", to_field="tweet_id",
    )
    brand = models.ForeignKey(
        Brand, on_delete=models.PROTECT, related_name="+",
        db_column="brand_id", to_field="nickname",
    )
    contract_version = models.CharField(max_length=64)
    taxonomy_version = models.CharField(max_length=64)
    prompt_version = models.CharField(max_length=64)
    model = models.CharField(max_length=256)
    source_language = models.CharField(max_length=64, blank=True, default="")
    input_context_fingerprint = models.CharField(max_length=64)
    outcome = models.CharField(max_length=32, choices=Outcome.choices)
    sentiment = models.ForeignKey(
        SentimentKey, on_delete=models.PROTECT, related_name="+",
        db_column="sentiment", to_field="key", blank=True, null=True,
    )
    china_nationalism = models.ForeignKey(
        NationalismKey, on_delete=models.PROTECT, related_name="+",
        db_column="china_nationalism", to_field="key", blank=True, null=True,
    )
    us_nationalism = models.ForeignKey(
        NationalismKey, on_delete=models.PROTECT, related_name="+",
        db_column="us_nationalism", to_field="key", blank=True, null=True,
    )
    china_national_stance = models.ForeignKey(
        NationalStanceKey,
        on_delete=models.PROTECT,
        related_name="+",
        db_column="china_national_stance",
        to_field="key",
        blank=True,
        null=True,
    )
    us_national_stance = models.ForeignKey(
        NationalStanceKey,
        on_delete=models.PROTECT,
        related_name="+",
        db_column="us_national_stance",
        to_field="key",
        blank=True,
        null=True,
    )
    selected_final_judgment = models.ForeignKey(
        "PostBrandClassificationJudgment",
        on_delete=models.SET_NULL,
        related_name="selected_states",
        blank=True,
        null=True,
    )
    classified_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "posts_brands_classification_states"
        indexes = [
            models.Index(
                fields=["brand", "outcome"],
                name="idx_pb_cls_state_brand_outcome",
            ),
            models.Index(fields=["contract_version"], name="idx_pb_cls_state_contract"),
        ]


class PostBrandAudienceTopic(models.Model):
    """One final Audience Topic assignment for a post-brand and concept."""

    pk = models.CompositePrimaryKey("post", "brand", "concept")
    post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        related_name="audience_topic_assignments",
        db_column="post_id",
        to_field="tweet_id",
    )
    brand = models.ForeignKey(
        Brand,
        on_delete=models.PROTECT,
        related_name="+",
        db_column="brand_id",
        to_field="nickname",
    )
    concept = models.ForeignKey(
        AudienceTopicConcept,
        on_delete=models.PROTECT,
        related_name="assignments",
        db_column="concept_id",
    )
    scheme = models.ForeignKey(
        AudienceTopicScheme,
        on_delete=models.PROTECT,
        related_name="assignments",
        db_column="scheme_key",
        to_field="key",
    )
    scheme_revision = models.PositiveSmallIntegerField()
    evidence = models.JSONField(default=dict)
    prompt_version = models.CharField(max_length=64)
    model = models.CharField(max_length=256)
    provider_role = models.CharField(max_length=64)
    final_judgment = models.ForeignKey(
        "PostBrandClassificationJudgment",
        on_delete=models.SET_NULL,
        related_name="audience_topic_assignments",
        blank=True,
        null=True,
    )
    assigned_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "posts_brands_audience_topics"
        indexes = [
            models.Index(
                fields=["brand", "concept"],
                name="idx_pb_aud_topic_brand_concept",
            ),
            models.Index(
                fields=["scheme", "scheme_revision"],
                name="idx_pb_aud_topic_scheme_rev",
            ),
        ]


class PostBrandGeopoliticalMode(models.Model):
    """One final Geopolitical mode assignment for a post-brand."""

    pk = models.CompositePrimaryKey("post", "brand", "geopolitical_mode")
    post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        related_name="geopolitical_mode_assignments",
        db_column="post_id",
        to_field="tweet_id",
    )
    brand = models.ForeignKey(
        Brand,
        on_delete=models.PROTECT,
        related_name="+",
        db_column="brand_id",
        to_field="nickname",
    )
    geopolitical_mode = models.ForeignKey(
        GeopoliticalModeKey,
        on_delete=models.PROTECT,
        related_name="assignments",
        db_column="geopolitical_mode_key",
        to_field="key",
    )
    taxonomy_version = models.CharField(max_length=64)
    evidence = models.JSONField(default=dict)
    prompt_version = models.CharField(max_length=64)
    model = models.CharField(max_length=256)
    provider_role = models.CharField(max_length=64)
    final_judgment = models.ForeignKey(
        "PostBrandClassificationJudgment",
        on_delete=models.SET_NULL,
        related_name="geopolitical_mode_assignments",
        blank=True,
        null=True,
    )
    assigned_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "posts_brands_geopolitical_modes"
        indexes = [
            models.Index(
                fields=["brand", "geopolitical_mode"],
                name="idx_pb_geo_mode_brand_mode",
            ),
            models.Index(
                fields=["taxonomy_version"],
                name="idx_pb_geo_mode_taxonomy",
            ),
        ]


class PostBrandClassificationJudgment(models.Model):
    """One stage record for a versioned post-brand judgment.

    The current projection in ``PostBrandClassificationState`` remains the
    read path for the dashboard.  This history records the primary proposal,
    completeness review, and reviewer-authoritative final decision without
    retaining prompts or source packets.  The publisher and its tests enforce
    the stage lineage and same post/brand/revision relationship; the database
    constraint only enforces the local parent-nullability shape.
    """

    class Stage(models.TextChoices):
        PRIMARY = "primary", "Primary"
        REVIEW = "review", "Review"
        CONTENT = "content", "Content"
        BRAND_INTERPRETATION = "brand_interpretation", "Brand interpretation"
        FINAL = "final", "Final"

    post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        related_name="classification_judgments",
        db_column="post_id",
        to_field="tweet_id",
    )
    brand = models.ForeignKey(
        Brand,
        on_delete=models.PROTECT,
        related_name="classification_judgments",
        db_column="brand_id",
        to_field="nickname",
    )
    revision_id = models.CharField(max_length=64)
    stage = models.CharField(max_length=32, choices=Stage.choices)
    canonical_judgment = models.JSONField()
    contract_version = models.CharField(max_length=64)
    taxonomy_version = models.CharField(max_length=64)
    prompt_version = models.CharField(max_length=64)
    model = models.CharField(max_length=256)
    provider_role = models.CharField(max_length=64)
    input_context_fingerprint = models.CharField(max_length=64)
    selector_version = models.CharField(max_length=64)
    validation_state = models.CharField(max_length=32)
    changes_json = models.JSONField(default=dict, db_default={})
    parent_judgment = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        related_name="children",
        blank=True,
        null=True,
    )
    content_judgment = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        related_name="content_finals",
        blank=True,
        null=True,
    )
    brand_interpretation_judgment = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        related_name="brand_interpretation_finals",
        blank=True,
        null=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "posts_brands_classification_judgments"
        constraints = [
            models.UniqueConstraint(
                fields=["post", "brand", "revision_id", "stage"],
                name="uq_pb_cls_judgment_revision_stage",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        stage="primary", parent_judgment__isnull=True,
                        content_judgment__isnull=True,
                        brand_interpretation_judgment__isnull=True,
                    )
                    | models.Q(
                        stage="review", parent_judgment__isnull=False,
                        content_judgment__isnull=True,
                        brand_interpretation_judgment__isnull=True,
                    )
                    | models.Q(
                        stage__in=["content", "brand_interpretation"],
                        parent_judgment__isnull=True,
                        content_judgment__isnull=True,
                        brand_interpretation_judgment__isnull=True,
                    )
                    | models.Q(
                        stage="final", parent_judgment__isnull=False,
                        content_judgment__isnull=True,
                        brand_interpretation_judgment__isnull=True,
                    )
                    | models.Q(
                        stage="final", parent_judgment__isnull=True,
                        content_judgment__isnull=False,
                        brand_interpretation_judgment__isnull=False,
                    )
                ),
                name="ck_pb_cls_judgment_parent",
            ),
        ]
        indexes = [
            models.Index(
                fields=["post", "brand", "-created_at"],
                name="idx_pb_cls_judgment_history",
            ),
            models.Index(
                fields=["revision_id", "stage"],
                name="idx_pb_cls_judgment_revision",
            ),
        ]


class PostBrandProductLabel(models.Model):
    """Independent product labels for a post-brand classification."""

    pk = models.CompositePrimaryKey("post", "brand", "product_label")
    post = models.ForeignKey(
        Post, on_delete=models.CASCADE, related_name="product_label_edges",
        db_column="post_id", to_field="tweet_id",
    )
    brand = models.ForeignKey(
        Brand, on_delete=models.PROTECT, related_name="+",
        db_column="brand_id", to_field="nickname",
    )
    product_label = models.ForeignKey(
        ProductLabelKey, on_delete=models.PROTECT, related_name="+",
        db_column="product_label_key", to_field="key",
    )

    class Meta:
        db_table = "posts_brands_product_labels"
        indexes = [
            models.Index(
                fields=["brand", "product_label"],
                name="idx_pb_product_brand_label",
            ),
        ]


class PostBrandDiscourse(models.Model):
    """(post x brand) signal table for per-act pragmatics.

    Composite PK (post, brand, discourse, act_id): a single tweet can have
    N speech-acts toward the same brand.  The two nationalism FKs are
    nullable during the backfill window.
    """

    pk = models.CompositePrimaryKey("post", "brand", "discourse", "act_id")
    post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        related_name="discourse_signals",
        db_column="post_id",
        to_field="tweet_id",
    )
    brand = models.ForeignKey(
        Brand,
        on_delete=models.PROTECT,
        related_name="+",
        db_column="brand_id",
        to_field="nickname",
    )
    discourse = models.ForeignKey(
        DiscourseKey,
        on_delete=models.PROTECT,
        related_name="+",
        db_column="discourse_key",
        to_field="key",
    )
    act_id = models.PositiveSmallIntegerField()
    china_nationalism = models.ForeignKey(
        NationalismKey,
        on_delete=models.PROTECT,
        related_name="+",
        db_column="china_nationalism",
        to_field="key",
        blank=True,
        null=True,
    )
    us_nationalism = models.ForeignKey(
        NationalismKey,
        on_delete=models.PROTECT,
        related_name="+",
        db_column="us_nationalism",
        to_field="key",
        blank=True,
        null=True,
    )

    class Meta:
        db_table = "posts_brands_discourse"
        indexes = [
            models.Index(
                fields=["brand", "discourse"],
                name="idx_post_brand_dis_b_dr",
            ),
            models.Index(
                fields=["brand", "china_nationalism"],
                name="idx_post_brand_dis_b_cn_nat",
            ),
            models.Index(
                fields=["brand", "us_nationalism"],
                name="idx_post_brand_dis_b_us_nat",
            ),
        ]


class PostUnsanctionedFlag(models.Model):
    """Per-post unsanctioned-flag assignment.

    Single PK on post (one flag-set row per post).  flags contains the
    JSON array of flag keys; flag_set is a generated column extracted
    from flags.
    """

    post = models.OneToOneField(
        Post,
        on_delete=models.CASCADE,
        related_name="unsanctioned_flags",
        db_column="post_id",
        to_field="tweet_id",
        primary_key=True,
    )
    flags = models.TextField()
    flag_set = models.JSONField(blank=True, null=True)
    evidence = models.TextField(blank=True, null=True)
    decided_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "posts_unsanctioned_flags"
        indexes = [
            models.Index(
                fields=["flag_set"], name="idx_unsanctioned_flag_set"
            ),
        ]


class PostUnsanctionedFlagAssignment(models.Model):
    """One known legacy flag assigned to a post-level assessment."""

    post_flag = models.ForeignKey(
        PostUnsanctionedFlag,
        db_column="post_id",
        on_delete=models.CASCADE,
        related_name="assignments",
    )
    flag = models.ForeignKey(
        UnsanctionedFlagKey,
        db_column="flag_key",
        on_delete=models.PROTECT,
    )

    class Meta:
        db_table = "post_unsanctioned_flag_assignments"
        constraints: ClassVar[list] = [
            models.UniqueConstraint(
                fields=["post_flag", "flag"],
                name="uq_post_unsanctioned_flag_assignment",
            ),
        ]


class PostUntrackedBrandPromotion(models.Model):
    """Current post-level promotion judgment, separate from legacy flags."""

    post = models.OneToOneField(
        Post,
        on_delete=models.CASCADE,
        related_name="untracked_brand_promotion",
        db_column="post_id",
        to_field="tweet_id",
        primary_key=True,
    )
    promotion_keys = models.JSONField(default=list)
    evidence = models.JSONField(default=dict)
    contract_version = models.CharField(max_length=64)
    taxonomy_version = models.CharField(max_length=64)
    prompt_version = models.CharField(max_length=64)
    model = models.CharField(max_length=256)
    provider_role = models.CharField(max_length=64)
    final_judgment = models.ForeignKey(
        "PostBrandClassificationJudgment",
        on_delete=models.SET_NULL,
        related_name="untracked_brand_promotions",
        blank=True,
        null=True,
    )
    decided_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "posts_untracked_brand_promotions"
        indexes = [
            models.Index(
                fields=["promotion_keys"],
                name="idx_post_untracked_promo_keys",
            ),
        ]


class UntrackedBrandPromotionEvidence(models.Model):
    """Visible promoted-subject evidence for one post-level promotion result."""

    id = models.BigAutoField(primary_key=True)
    promotion = models.ForeignKey(
        PostUntrackedBrandPromotion,
        on_delete=models.CASCADE,
        related_name="subject_evidence",
        db_column="promotion_post_id",
        to_field="post_id",
    )
    brand_discovery_candidate = models.ForeignKey(
        "BrandDiscoveryCandidate",
        on_delete=models.PROTECT,
        related_name="untracked_brand_promotion_evidence",
    )
    source_post = models.ForeignKey(
        Post,
        on_delete=models.PROTECT,
        related_name="untracked_brand_promotion_evidence",
        db_column="source_post_id",
        to_field="tweet_id",
    )
    native_account_id = models.TextField(db_column="exact_matched_account_id", null=True, editable=False)
    exact_matched_account = models.ForeignKey(
        Account,
        on_delete=models.SET_NULL,
        related_name="untracked_brand_promotion_evidence",
        db_column="matched_account_key",
        to_field="account_key",
        blank=True,
        null=True,
    )
    observed_name = models.TextField()
    aliases = models.JSONField(default=list)
    handles = models.JSONField(default=list)
    domains = models.JSONField(default=list)
    products = models.JSONField(default=list)
    hashtags = models.JSONField(default=list)
    evidence_spans = models.JSONField(default=list)
    subject_identity = models.CharField(max_length=64)
    first_seen_at = models.DateTimeField()
    last_seen_at = models.DateTimeField()
    recurrence_count = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "untracked_brand_promotion_evidence"
        ordering = ["source_post_id", "id"]
        indexes = [
            models.Index(
                fields=["brand_discovery_candidate", "-last_seen_at"],
                name="idx_untracked_promo_cand_last",
            ),
            models.Index(
                fields=["exact_matched_account", "-last_seen_at"],
                name="idx_untracked_promo_acct_last",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["promotion", "subject_identity"],
                name="uq_untracked_promo_subject_identity",
            ),
            models.CheckConstraint(
                condition=models.Q(last_seen_at__gte=models.F("first_seen_at")),
                name="ck_untracked_promo_evidence_window",
            ),
            models.CheckConstraint(
                condition=models.Q(recurrence_count__gte=1),
                name="ck_untracked_promo_evidence_recurrence",
            ),
            models.CheckConstraint(
                condition=models.Q(source_post=models.F("promotion")),
                name="ck_untracked_promo_evidence_source_post",
            ),
        ]


class AccountPostAppearance(models.Model):
    pk = models.CompositePrimaryKey("account", "post")
    native_account_id = models.TextField(db_column="author_id", null=True, editable=False)
    account = models.ForeignKey(
        Account,
        on_delete=models.CASCADE,
        related_name="appearances",
        db_column="account_key",
        to_field="account_key",
    )
    post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        related_name="appearances",
        db_column="tweet_id",
        to_field="tweet_id",
    )
    role_at_time = models.TextField(blank=True, null=True)
    source_query_ids = models.TextField(blank=True, null=True)

    class Meta:
        db_table = "account_post_appearances"
        indexes = [
            models.Index(fields=["post"], name="idx_acct_post_app_post_id"),
        ]


# ============================================================================
# Products
# ============================================================================


class Product(models.Model):
    id = models.BigAutoField(primary_key=True)
    product_key = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    repo_id = models.CharField(
        max_length=256,
        unique=True,
        db_collation="case_insensitive",
        blank=True,
        null=True,
    )
    product_type = models.ForeignKey(ProductType, blank=True, null=True, on_delete=models.PROTECT)
    brand = models.ForeignKey(
        Brand,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="products",
        db_column="brand_id",
        to_field="nickname",
    )
    publisher_account = models.ForeignKey(
        Account,
        on_delete=models.PROTECT,
        blank=True,
        null=True,
        related_name="products",
        db_column="publisher_account_key",
        to_field="account_key",
    )
    hf_type = models.TextField(default="model")
    display_name = models.TextField(blank=True, null=True)
    author = models.TextField(blank=True, null=True)
    sha = models.TextField(blank=True, null=True)
    private = models.BooleanField(blank=True, null=True)
    gating_state = models.ForeignKey(ModelGatingState, blank=True, null=True, on_delete=models.PROTECT)
    disabled = models.BooleanField(blank=True, null=True)
    pipeline_tag = models.ForeignKey(ModelTask, blank=True, null=True, on_delete=models.PROTECT)
    library_name = models.ForeignKey(SoftwareLibrary, blank=True, null=True, on_delete=models.PROTECT)
    downloads = models.BigIntegerField(blank=True, null=True)
    downloads_all_time = models.BigIntegerField(blank=True, null=True)
    download_velocity = models.FloatField(blank=True, null=True)
    likes = models.BigIntegerField(blank=True, null=True)
    trending_score = models.FloatField(blank=True, null=True)
    paperswithcode_id = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(blank=True, null=True)
    last_modified = models.DateTimeField(blank=True, null=True)
    tags = models.JSONField(blank=True, null=True, db_column="tags_json")
    siblings = models.JSONField(blank=True, null=True, db_column="siblings_json")
    card_data = models.JSONField(blank=True, null=True, db_column="card_data_json")
    config = models.JSONField(blank=True, null=True, db_column="config_json")
    spaces = models.JSONField(blank=True, null=True, db_column="spaces_json")
    raw = models.JSONField(blank=True, null=True, db_column="raw_json")
    hf_metadata = models.JSONField(default=dict, blank=True)
    collected_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def clean(self):
        from django.core.exceptions import ValidationError

        from core.official_company_offerings import TYPES

        super().clean()
        if self.product_type_id and not ProductType.objects.filter(
            pk=self.product_type_id, code__in=TYPES
        ).exists():
            raise ValidationError({"product_type": "Invalid current product category"})

    @property
    def product_type_code(self):
        return self.product_type.code if self.product_type_id else None

    @property
    def hf_namespace(self):
        from core.account_identity import publisher_identifier

        publisher = self.publisher_account if self.publisher_account_id else None
        return publisher_identifier(publisher) if publisher and publisher.data_source_id == "hf" else None

    @property
    def publisher_ownership(self):
        if not self.publisher_account_id:
            return None
        links = list(self.publisher_account.companies.all())
        if len(links) > 1:
            raise ValueError("conflicting publisher company ownership")
        return links[0] if links else None

    class Meta:
        db_table = "products"
        indexes = [
            models.Index(fields=["brand"], name="idx_products_brand"),
            models.Index(fields=["publisher_account"], name="idx_products_publisher_account"),
            models.Index(
                fields=["collected_at"], name="idx_products_collected_at"
            ),
        ]
        ordering = ["display_name", "id"]

    def __str__(self) -> str:
        return self.repo_id or self.display_name or str(self.product_key)


class PostBrandProduct(models.Model):
    """Source-backed assertion that a post names an exact Product."""

    pk = models.CompositePrimaryKey("post", "brand", "product")
    post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        related_name="product_edges",
        db_column="post_id",
        to_field="tweet_id",
    )
    brand = models.ForeignKey(
        Brand,
        on_delete=models.PROTECT,
        related_name="product_evidence",
        db_column="brand_id",
        to_field="nickname",
    )
    product = models.ForeignKey(
        Product,
        on_delete=models.PROTECT,
        related_name="post_evidence",
    )
    observed_name = models.TextField()
    source_evidence = models.JSONField(default=dict)
    verification_policy_version = models.CharField(max_length=128)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "posts_brands_products"
        indexes = [
            models.Index(fields=["product", "post"], name="idx_pbp_product_post"),
        ]


class ProductAlias(models.Model):
    """Non-canonical alternate spelling or provider slug resolving to a Product."""

    class AliasKind(models.TextChoices):
        PROVIDER_SLUG = "provider_slug", "Provider slug"
        RELEASE_CLAIM = "release_claim", "Release claim"
        RUNTIME_OBSERVED = "runtime_observed", "Runtime observed"
        MANUAL_ALIAS = "manual_alias", "Manual alias"

    class TrustStatus(models.TextChoices):
        OBSERVED = "observed", "Observed"
        CORROBORATED = "corroborated", "Corroborated"
        CONFIRMED = "confirmed", "Confirmed"
        REJECTED = "rejected", "Rejected"

    id = models.BigAutoField(primary_key=True)
    product = models.ForeignKey(
        Product,
        on_delete=models.PROTECT,
        related_name="aliases",
        db_index=False,
    )
    alias = models.TextField()
    normalized_alias = models.CharField(max_length=256, db_collation="C")
    alias_kind = models.CharField(max_length=32, choices=AliasKind.choices)
    trust_status = models.CharField(max_length=16, choices=TrustStatus.choices)
    scoped_brand = models.ForeignKey(
        Brand,
        to_field="nickname",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="scoped_product_aliases",
    )
    source = models.ForeignKey(
        "DataSource",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="product_aliases",
    )
    source_subject_mapping = models.ForeignKey(
        "SourceSubjectMapping",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="product_aliases",
        db_index=False,
    )
    policy_version = models.CharField(max_length=64)
    reviewed_by = models.TextField(blank=True, default="")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_reason = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "product_aliases"
        indexes: ClassVar[list] = [
            models.Index(
                fields=["normalized_alias", "alias_kind", "trust_status"],
                name="idx_product_alias_lookup",
            ),
            models.Index(
                fields=["product", "trust_status"],
                name="idx_pa_product_trust",
            ),
            models.Index(
                fields=["source_subject_mapping"],
                condition=models.Q(source_subject_mapping__isnull=False),
                name="idx_product_alias_mapping",
            ),
        ]
        constraints: ClassVar[list] = [
            models.UniqueConstraint(
                fields=["product", "normalized_alias"],
                condition=models.Q(source_subject_mapping__isnull=True),
                name="uq_product_alias_non_mapping",
            ),
            models.UniqueConstraint(
                fields=["product", "source_subject_mapping", "normalized_alias"],
                condition=models.Q(source_subject_mapping__isnull=False),
                name="uq_product_alias_mapping",
            ),
            models.CheckConstraint(
                condition=models.Q(alias__regex=r"\S"),
                name="ck_product_alias_nonblank",
            ),
            models.CheckConstraint(
                condition=models.Q(normalized_alias__regex=r"\S")
                & ~models.Q(normalized_alias__regex=r"^\s|\s$"),
                name="ck_product_alias_normalized_nonblank",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    alias_kind__in=[
                        "provider_slug",
                        "release_claim",
                        "runtime_observed",
                        "manual_alias",
                    ]
                ),
                name="ck_product_alias_kind",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    trust_status__in=[
                        "observed",
                        "corroborated",
                        "confirmed",
                        "rejected",
                    ]
                ),
                name="ck_product_alias_trust_status",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        alias_kind="provider_slug",
                        source_subject_mapping__isnull=False,
                        source__isnull=False,
                    )
                    | (
                        ~models.Q(alias_kind="provider_slug")
                        & models.Q(source_subject_mapping__isnull=True)
                    )
                ),
                name="ck_product_alias_provider_mapping",
            ),
            models.CheckConstraint(
                condition=(
                    ~models.Q(
                        alias_kind__in=[
                            "provider_slug",
                            "release_claim",
                            "manual_alias",
                        ]
                    )
                    | models.Q(trust_status__in=["confirmed", "rejected"])
                ),
                name="ck_product_alias_confirmed_kinds",
            ),
            models.CheckConstraint(
                condition=models.Q(policy_version__regex=r"\S"),
                name="ck_product_alias_policy_version",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.alias} -> {self.product_id} ({self.alias_kind}/{self.trust_status})"


class ProductAliasEvidence(models.Model):
    """One source post or claim observation witnessing a ProductAlias."""

    id = models.BigAutoField(primary_key=True)
    product_alias = models.ForeignKey(
        ProductAlias,
        on_delete=models.CASCADE,
        related_name="evidence_rows",
    )
    source_post = models.ForeignKey(
        Post,
        to_field="tweet_id",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="product_alias_evidence",
    )
    source_claim = models.ForeignKey(
        "EventDossierClaim",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="product_alias_evidence",
    )
    author_account = models.ForeignKey(
        Account,
        to_field="account_key",
        db_column="author_account_key",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="product_alias_evidence",
        db_index=False,
    )
    root_post_id = models.TextField(blank=True, default="")
    observed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "product_alias_evidence"
        indexes: ClassVar[list] = [
            models.Index(
                fields=["product_alias", "author_account"],
                condition=models.Q(author_account__isnull=False),
                name="idx_pae_alias_author",
            ),
        ]
        constraints: ClassVar[list] = [
            models.UniqueConstraint(
                fields=["product_alias", "source_post"],
                condition=models.Q(source_post__isnull=False, source_claim__isnull=True),
                name="uq_product_alias_evidence_post",
            ),
            models.UniqueConstraint(
                fields=["product_alias", "source_claim"],
                condition=models.Q(source_claim__isnull=False),
                name="uq_product_alias_evidence_claim",
            ),
            models.CheckConstraint(
                condition=models.Q(source_post__isnull=False)
                | models.Q(source_claim__isnull=False),
                name="ck_product_alias_evidence_source",
            ),
        ]


class ProductVerificationProposal(models.Model):
    REVIEW_STATUSES = (
        ("pending", "Pending"),
        ("approved", "Approved"),
        ("rejected", "Rejected"),
    )

    class HFOutcome(models.TextChoices):
        PENDING = "pending", "Pending"
        MATCHED = "matched", "Matched"
        MISSING = "missing", "Missing"
        PRIVATE = "private", "Private"
        TIMEOUT = "timeout", "Timeout"
        THROTTLED = "throttled", "Throttled"
        ERROR = "error", "Error"
        MALFORMED = "malformed", "Malformed"
        DEFERRED = "deferred", "Deferred"

    id = models.BigAutoField(primary_key=True)
    proposal_key = models.CharField(max_length=64, unique=True)
    source_post = models.ForeignKey(
        Post, on_delete=models.PROTECT, related_name="product_verification_proposals",
        db_column="source_post_id", to_field="tweet_id",
    )
    source_dossier = models.ForeignKey(
        "EventDossier", on_delete=models.PROTECT, blank=True, null=True,
        related_name="product_verification_proposals",
    )
    proposed_brand = models.ForeignKey(
        Brand, on_delete=models.PROTECT, blank=True, null=True,
        related_name="product_verification_proposals", to_field="nickname",
    )
    proposed_candidate = models.ForeignKey(
        "BrandDiscoveryCandidate", on_delete=models.PROTECT, blank=True, null=True,
        related_name="product_verification_proposals",
    )
    native_account_id = models.TextField(db_column="author_id", null=True, editable=False)
    account = models.ForeignKey(
        Account, on_delete=models.PROTECT, related_name="product_verification_proposals",
        db_column="account_key", to_field="account_key",
    )
    account_handle_snapshot = models.CharField(max_length=64, blank=True, default="")
    observed_name = models.TextField()
    candidate_repo_id = models.CharField(max_length=256, blank=True, default="")
    account_evidence = models.JSONField(default=dict)
    hf_evidence = models.JSONField(default=dict)
    hf_outcome = models.CharField(
        max_length=16, choices=HFOutcome.choices, default=HFOutcome.PENDING,
    )
    policy_version = models.CharField(max_length=128)
    rule_trace = models.JSONField(default=list)
    review_status = models.CharField(
        max_length=16, choices=REVIEW_STATUSES, default="pending",
    )
    resolved_product = models.ForeignKey(
        Product, on_delete=models.PROTECT, blank=True, null=True,
        related_name="verification_proposals",
    )
    attempted_at = models.DateTimeField(blank=True, null=True)
    next_attempt_at = models.DateTimeField(blank=True, null=True)
    verification_claim_token = models.UUIDField(blank=True, null=True)
    verification_claim_expires_at = models.DateTimeField(blank=True, null=True)
    reviewer = models.TextField(blank=True, null=True)
    review_reason = models.TextField(blank=True, default="")
    reviewed_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "product_verification_proposals"
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(proposed_brand__isnull=False, proposed_candidate__isnull=True)
                    | models.Q(proposed_brand__isnull=True, proposed_candidate__isnull=False)
                ),
                name="ck_product_proposal_one_owner",
            ),
        ]
        indexes = [
            models.Index(fields=["hf_outcome", "next_attempt_at"], name="idx_product_proposal_due"),
        ]


class CollectionScopeRun(models.Model):
    search_query = models.ForeignKey("SearchQuery", null=True, db_index=False, on_delete=models.PROTECT,
                                     related_name="collection_scopes")
    content_call = models.ForeignKey("OriginalContentCall", null=True, db_index=False, on_delete=models.PROTECT,
                                     related_name="collection_scopes")
    run = models.ForeignKey(
        "CollectionRun", on_delete=models.CASCADE, related_name="scopes"
    )
    scope_kind = models.CharField(max_length=32, default="namespace")
    scope_key = models.CharField(max_length=256)
    source_dataset = models.ForeignKey("SourceDataset", null=True, on_delete=models.PROTECT)
    job_target = models.ForeignKey("CollectionJobTarget", null=True, on_delete=models.PROTECT, related_name="scopes")
    projection_contract = models.ForeignKey("MetricCollectionContract", null=True, on_delete=models.PROTECT, related_name="projection_scopes")
    parent_scope = models.ForeignKey("self", null=True, on_delete=models.PROTECT, related_name="child_scopes")
    prerequisite_scope = models.ForeignKey("self", null=True, on_delete=models.PROTECT, related_name="dependent_scopes")
    phase = models.CharField(max_length=32, null=True)
    resource_observation = models.ForeignKey("CollectionObservation", null=True, on_delete=models.PROTECT, related_name="resource_scopes")
    result_run = models.ForeignKey(
        "CollectionRun", null=True, on_delete=models.PROTECT,
        related_name="archive_import_scopes",
    )
    resource_path = models.TextField(null=True)
    admission_outcome = models.CharField(max_length=32, null=True)
    confidence_pct = models.PositiveSmallIntegerField(null=True)
    reviewed_by = models.TextField(null=True)
    reviewed_at = models.DateTimeField(null=True)
    requested_start_at = models.DateTimeField(null=True)
    requested_end_at = models.DateTimeField(null=True)
    requested_start_date = models.DateField(null=True)
    requested_end_date = models.DateField(null=True)
    requested_revision = models.TextField(null=True)
    execution_state = models.CharField(max_length=16, default="pending", db_default="pending")
    coverage_state = models.CharField(max_length=16, default="pending", db_default="pending")
    error_code = models.CharField(max_length=64, null=True)
    retry_at = models.DateTimeField(null=True)
    legacy_archive = models.ForeignKey("CollectionEvidenceArchive", null=True, on_delete=models.PROTECT, related_name="legacy_scopes")
    cursor = models.TextField(null=True, blank=True)
    enumeration_complete = models.BooleanField(default=False)
    outcome = models.CharField(max_length=64, default="pending")
    raw_count = models.BigIntegerField(default=0)
    checkpoint_ordinal = models.PositiveIntegerField(null=True)
    pages_received = models.PositiveIntegerField(null=True)
    raw_count_known = models.BooleanField(null=True)
    received_ids_known = models.BooleanField(null=True)
    prefetch_replayed = models.BooleanField(null=True)
    response_status_code = models.PositiveSmallIntegerField(null=True)
    retry_after_seconds = models.PositiveIntegerField(null=True)

    @property
    def recorded_cursors(self):
        from core.collection_cursors import scope_cursor_history

        return scope_cursor_history(self)

    class Meta:
        db_table = "collection_scope_runs"
        indexes = [
            models.Index(fields=["content_call"], name="idx_chatter_scope_call"),
            models.Index(fields=["search_query"], name="idx_chatter_scope_query"),
            models.Index(
                fields=["retry_at", "id"], name="idx_pending_pub_admission",
                condition=models.Q(scope_kind="pending_publication_admission", outcome="pending"),
            ),
            models.Index(
                fields=["retry_at", "id"], name="idx_rel_metric_followup_due",
                condition=models.Q(scope_kind="release_metric_followup", outcome="pending"),
            ),
            models.Index(
                fields=["retry_at", "id"], name="idx_rel_source_detect_due",
                condition=models.Q(scope_kind="release_detection", outcome="pending"),
            ),
            models.Index(
                fields=["retry_at", "id"], name="idx_rel_mapping_recon_due",
                condition=models.Q(scope_kind="release_mapping_reconcile", outcome="pending"),
            ),
            models.Index(
                fields=["retry_at", "run", "id"], name="idx_rel_integration_due",
                condition=models.Q(scope_kind="release_integration", outcome="pending"),
            ),
            models.Index(
                fields=["run", "id"], name="idx_rel_numeric_proj_due",
                condition=models.Q(scope_kind="numeric_projection", outcome="pending"),
            ),
        ]
        constraints = (
            models.UniqueConstraint(
                fields=["run", "scope_kind", "scope_key"],
                name="uq_collection_run_scope",
            ),
            models.CheckConstraint(
                condition=models.Q(result_run__isnull=True) | models.Q(scope_kind="archive_import"),
                name="ck_scope_result_run_kind",
            ),
            models.UniqueConstraint(
                fields=["parent_scope", "checkpoint_ordinal"],
                name="uq_scope_checkpoint_ordinal",
            ),
            models.CheckConstraint(
                condition=(models.Q(scope_kind="x_page_checkpoint", parent_scope__isnull=False,
                                    checkpoint_ordinal__isnull=False, raw_count_known__isnull=False,
                                    received_ids_known__isnull=False, raw_count__gte=0)
                           | (~models.Q(scope_kind="x_page_checkpoint")
                              & models.Q(checkpoint_ordinal__isnull=True, pages_received__isnull=True,
                                         raw_count_known__isnull=True, received_ids_known__isnull=True,
                                         prefetch_replayed__isnull=True, response_status_code__isnull=True,
                                         retry_after_seconds__isnull=True))),
                name="ck_scope_page_receipt",
            ),
            models.CheckConstraint(
                condition=models.Q(response_status_code__isnull=True)
                | models.Q(response_status_code__gte=100, response_status_code__lte=599),
                name="ck_scope_page_http_status",
            ),
        )


# ============================================================================
# Attribution map
# ============================================================================


class BrandSearchTerm(models.Model):
    pk = models.CompositePrimaryKey("brand", "term")
    brand = models.ForeignKey(
        Brand,
        on_delete=models.CASCADE,
        related_name="search_terms",
        db_column="brand_id",
        to_field="nickname",
    )
    term = models.TextField()
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "brand_search_terms"


class BrandKeyword(models.Model):
    pk = models.CompositePrimaryKey("brand", "pattern")
    brand = models.ForeignKey(
        Brand,
        on_delete=models.CASCADE,
        related_name="keywords",
        db_column="brand_id",
        to_field="nickname",
    )
    pattern = models.TextField()
    is_regex = models.BooleanField(default=False)
    added_at = models.DateTimeField(auto_now_add=True)
    is_primary = models.BooleanField(default=False)

    class Meta:
        db_table = "brand_keywords"
        indexes = [
            models.Index(
                fields=["brand"], name="idx_brand_keywords_brand_id"
            ),
        ]


class BrandHashtag(models.Model):
    pk = models.CompositePrimaryKey("brand", "hashtag")
    brand = models.ForeignKey(
        Brand,
        on_delete=models.CASCADE,
        related_name="hashtags",
        db_column="brand_id",
        to_field="nickname",
    )
    hashtag = models.TextField(db_column="tag")
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "brand_hashtags"
        indexes = [
            models.Index(
                fields=["brand"], name="idx_brand_hashtags_brand_id"
            ),
        ]


# ============================================================================
# Cycle / introspection
# ============================================================================


class SearchQuery(models.Model):
    id = models.BigAutoField(primary_key=True)
    query_id = models.TextField(unique=True)
    query_text = models.TextField(null=True)
    brand = models.ForeignKey(
        Brand,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="+",
        db_column="brand_id",
        to_field="nickname",
    )
    keywords = models.JSONField(blank=True, null=True, db_column="keywords_json")
    plan_calls_run_id = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    development = models.ForeignKey("EditorialStory", null=True, on_delete=models.PROTECT,
                                     related_name="search_queries")
    previous_version = models.ForeignKey("self", null=True, on_delete=models.PROTECT,
                                         related_name="next_versions")

    class Meta:
        db_table = "search_queries"
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(condition=~models.Q(previous_version=models.F("id")),
                                   name="ck_query_version_not_self"),
        ]
        indexes = [
            models.Index(
                fields=["brand"], name="idx_search_queries_brand_id"
            ),
        ]


class AccountQueryMembership(models.Model):
    """A query associated with an account, optionally at one saved appearance."""

    account = models.ForeignKey(
        Account, on_delete=models.CASCADE, related_name="query_memberships",
        db_column="account_key",
    )
    search_query = models.ForeignKey(
        SearchQuery, on_delete=models.PROTECT, related_name="account_memberships",
    )
    post = models.ForeignKey(
        Post, null=True, on_delete=models.CASCADE,
        related_name="account_query_memberships", db_column="post_id",
        to_field="tweet_id",
    )
    observation = models.ForeignKey(
        "CollectionObservation", null=True, on_delete=models.PROTECT,
        related_name="account_query_memberships",
    )
    imported_at = models.DateTimeField(null=True)

    class Meta:
        db_table = "account_query_memberships"
        constraints: ClassVar[list] = [
            models.UniqueConstraint(
                fields=["account", "search_query", "post"],
                nulls_distinct=False,
                name="uq_account_query_membership",
            ),
            models.CheckConstraint(
                condition=models.Q(observation__isnull=True) | models.Q(post__isnull=False),
                name="ck_account_query_observation_post",
            ),
        ]


class CallState(models.Model):
    """Cursor tracker for per-call brand harvest cycles.

    Composite PK on (brand_id, call_id, call_kind, bucket, query_id).
    brand_id uses nickname slugs (e.g. "deepseek" or "*" for fan-in).
    """

    pk = models.CompositePrimaryKey(
        "brand_id", "call_id", "call_kind", "bucket", "query_id"
    )
    brand_id = models.TextField()
    call_id = models.TextField()
    call_kind = models.TextField()
    bucket = models.TextField(blank=True, default="")
    query_id = models.TextField()
    last_completed_at = models.DateTimeField(blank=True, null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "call_state"
        indexes = [
            models.Index(
                fields=["last_completed_at"],
                name="idx_call_state_completed_at",
            ),
        ]


@dataclass(frozen=True)
class BacklogNormalizationResult:
    """Durable ownership result consumed by the later cursor-transfer unit."""

    outcome: Literal[
        "created", "duplicate", "coalesced", "capacity_refused"
    ]
    ownership_recorded: bool
    window_id: int | None
    merged_count: int = 0


class HarvestBacklogWindowManager(models.Manager):
    _IDENTITY_FIELDS = frozenset(
        {"brand_id", "call_id", "call_kind", "bucket", "query_id"}
    )

    def normalize_residual(
        self,
        *,
        call_identity: dict[str, str],
        original_since,
        original_until,
        remaining_since,
        remaining_until,
        reason_code: str,
        pending_limit: int,
        quarantined_limit: int,
        state: str = "pending",
    ) -> BacklogNormalizationResult:
        """Record a bounded residual without transferring cursor ownership.

        The CallState lock serializes capacity checks and interval normalization
        for one complete call identity. The caller remains responsible for
        updating CallState in the surrounding transaction.
        """

        if set(call_identity) != self._IDENTITY_FIELDS:
            raise ValueError("call_identity must contain the full call identity")

        with transaction.atomic():
            call_state = (
                CallState.objects.select_for_update()
                .filter(**call_identity)
                .first()
            )
            if call_state is None:
                raise ValueError("CallState must exist before recording a residual")

            if original_since >= original_until:
                raise ValueError("original interval must be increasing")
            if remaining_since >= remaining_until:
                raise ValueError("remaining interval must be increasing")
            if (
                remaining_since < original_since
                or remaining_until > original_until
            ):
                raise ValueError("remaining interval must be within original bounds")
            if state not in {"pending", "quarantined"}:
                raise ValueError("new residual state must be pending or quarantined")
            if pending_limit <= 0 or quarantined_limit <= 0:
                raise ValueError("backlog row ceilings must be positive")

            identity_rows = self.select_for_update().filter(**call_identity)
            exact = identity_rows.filter(
                remaining_since=remaining_since,
                remaining_until=remaining_until,
            ).first()
            if exact is not None:
                if exact.state == state:
                    return BacklogNormalizationResult(
                        outcome="duplicate",
                        ownership_recorded=True,
                        window_id=exact.pk,
                    )
                return BacklogNormalizationResult(
                    outcome="capacity_refused",
                    ownership_recorded=False,
                    window_id=None,
                )

            if state in {"pending", "quarantined"}:
                merged_since = remaining_since
                merged_until = remaining_until
                candidates = {}
                while True:
                    adjacent = identity_rows.filter(
                        state=state,
                        remaining_since__lte=merged_until + timedelta(seconds=1),
                        remaining_until__gte=merged_since - timedelta(seconds=1),
                    ).exclude(pk__in=candidates)
                    additions = list(adjacent.order_by("first_seen_at", "pk"))
                    if not additions:
                        break
                    for candidate in additions:
                        candidates[candidate.pk] = candidate
                        merged_since = min(merged_since, candidate.remaining_since)
                        merged_until = max(merged_until, candidate.remaining_until)

                if candidates:
                    windows = list(candidates.values())
                    keeper = windows[0]
                    secondary_ids = [window.pk for window in windows[1:]]
                    if secondary_ids:
                        self.filter(pk__in=secondary_ids).delete()
                    keeper.original_since = min(
                        original_since,
                        *(window.original_since for window in windows),
                    )
                    keeper.original_until = max(
                        original_until,
                        *(window.original_until for window in windows),
                    )
                    keeper.remaining_since = merged_since
                    keeper.remaining_until = merged_until
                    keeper.save(
                        update_fields=[
                            "original_since",
                            "original_until",
                            "remaining_since",
                            "remaining_until",
                            "last_seen_at",
                        ]
                    )
                    return BacklogNormalizationResult(
                        outcome="coalesced",
                        ownership_recorded=True,
                        window_id=keeper.pk,
                        merged_count=len(windows) + 1,
                    )

            if state == "pending":
                limit = pending_limit
                capacity_states = ["pending", "claimed"]
            else:
                limit = quarantined_limit
                capacity_states = ["quarantined"]
            if identity_rows.filter(state__in=capacity_states).count() >= limit:
                return BacklogNormalizationResult(
                    outcome="capacity_refused",
                    ownership_recorded=False,
                    window_id=None,
                )

            window = self.create(
                **call_identity,
                original_since=original_since,
                original_until=original_until,
                remaining_since=remaining_since,
                remaining_until=remaining_until,
                state=state,
                reason_code=reason_code,
            )
            return BacklogNormalizationResult(
                outcome="created",
                ownership_recorded=True,
                window_id=window.pk,
            )

    def recover_expired_claims(self, *, now=None) -> int:
        now = now or timezone.now()
        return self.filter(
            state="claimed", claim_expires_at__lte=now
        ).update(
            state="pending",
            claim_owner="",
            claim_run_id="",
            claimed_at=None,
            claim_expires_at=None,
        )

    def claim_next(
        self,
        *,
        owner: str,
        run_id: str,
        claim_expires_at,
        now=None,
        call_identity: dict[str, str] | None = None,
        include_quarantined: bool = False,
        only_quarantined: bool = False,
        exclude_ids=(),
    ):
        """Claim one due interval with PostgreSQL skip-locked semantics.

        ``exclude_ids`` lets one replay loop skip windows it already tried.
        """

        now = now or timezone.now()
        with transaction.atomic():
            self.recover_expired_claims(now=now)
            states = ["quarantined"] if only_quarantined else ["pending"]
            if include_quarantined and not only_quarantined:
                states.append("quarantined")
            candidates = self.select_for_update(skip_locked=True).filter(
                state__in=states
            ).filter(
                models.Q(next_attempt_at__isnull=True)
                | models.Q(next_attempt_at__lte=now)
            )
            if call_identity:
                candidates = candidates.filter(**call_identity)
            if exclude_ids:
                candidates = candidates.exclude(pk__in=list(exclude_ids))
            window = candidates.order_by("first_seen_at", "remaining_since", "pk").first()
            if window is None:
                return None
            window.state = "claimed"
            window.attempts += 1
            window.claim_owner = owner[:128]
            window.claim_run_id = run_id[:128]
            window.claimed_at = now
            window.claim_expires_at = claim_expires_at
            window.save(
                update_fields=[
                    "state",
                    "attempts",
                    "claim_owner",
                    "claim_run_id",
                    "claimed_at",
                    "claim_expires_at",
                    "last_seen_at",
                ]
            )
            return window


class HarvestBacklogWindow(models.Model):
    """Bounded recall-debt metadata; tweet/provider payloads never live here."""

    class State(models.TextChoices):
        PENDING = "pending", "Pending"
        CLAIMED = "claimed", "Claimed"
        QUARANTINED = "quarantined", "Quarantined"
        WAIVED = "waived", "Waived"

    brand_id = models.TextField()
    call_id = models.TextField()
    call_kind = models.TextField()
    bucket = models.TextField(blank=True, default="")
    query_id = models.TextField()
    original_since = models.DateTimeField()
    original_until = models.DateTimeField()
    remaining_since = models.DateTimeField()
    remaining_until = models.DateTimeField()
    state = models.CharField(
        max_length=16, choices=State.choices, default=State.PENDING
    )
    reason_code = models.CharField(max_length=64)
    attempts = models.PositiveSmallIntegerField(default=0)
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)
    next_attempt_at = models.DateTimeField(blank=True, null=True)
    claim_owner = models.CharField(max_length=128, blank=True, default="")
    claim_run_id = models.CharField(max_length=128, blank=True, default="")
    claimed_at = models.DateTimeField(blank=True, null=True)
    claim_expires_at = models.DateTimeField(blank=True, null=True)
    quarantine_reason = models.CharField(max_length=128, blank=True, default="")
    quarantined_at = models.DateTimeField(blank=True, null=True)
    waiver_reason = models.CharField(max_length=128, blank=True, default="")
    waived_at = models.DateTimeField(blank=True, null=True)

    objects = HarvestBacklogWindowManager()

    class Meta:
        db_table = "harvest_backlog_windows"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(original_since__lt=models.F("original_until")),
                name="ck_hbw_original_interval",
            ),
            models.CheckConstraint(
                condition=models.Q(remaining_since__lt=models.F("remaining_until")),
                name="ck_hbw_remaining_interval",
            ),
            models.CheckConstraint(
                condition=models.Q(remaining_since__gte=models.F("original_since")),
                name="ck_hbw_remaining_start",
            ),
            models.CheckConstraint(
                condition=models.Q(remaining_until__lte=models.F("original_until")),
                name="ck_hbw_remaining_end",
            ),
            models.UniqueConstraint(
                fields=[
                    "brand_id",
                    "call_id",
                    "call_kind",
                    "bucket",
                    "query_id",
                    "remaining_since",
                    "remaining_until",
                ],
                name="uq_hbw_call_remaining",
            ),
        ]
        indexes = [
            models.Index(
                fields=[
                    "brand_id",
                    "call_id",
                    "call_kind",
                    "bucket",
                    "query_id",
                    "state",
                    "remaining_since",
                ],
                name="idx_hbw_call_state_since",
            ),
            models.Index(
                fields=["state", "next_attempt_at"], name="idx_hbw_state_due"
            ),
            models.Index(fields=["claim_expires_at"], name="idx_hbw_claim_expiry"),
        ]


# ============================================================================
# Trend narrative publication + outbound-call ledger
# ============================================================================


class TrendNarrative(models.Model):
    """One durable attempt/version for a shared fixed-window headline.

    The table is intentionally both the publication cache and the outbound
    call ledger.  A source cycle can consume at most one irreversible provider
    slot per window, while a valid current row remains servable across later
    failures.
    """

    class Status(models.TextChoices):
        CHECKED = "checked", "Checked"
        SUPPRESSED = "suppressed", "Suppressed"
        GENERATING = "generating", "Generating"
        ABANDONED = "abandoned", "Abandoned"
        FAILED = "failed", "Failed"
        PUBLISHED = "published", "Published"
        SUPERSEDED = "superseded", "Superseded"

    source_cycle_id = models.CharField(max_length=128)
    window_days = models.PositiveSmallIntegerField()
    status = models.CharField(max_length=16, choices=Status.choices)
    semantic_fingerprint = models.CharField(max_length=64, blank=True, default="")
    publication_epoch = models.PositiveIntegerField(default=1)
    is_current = models.BooleanField(default=False)

    facts_as_of = models.DateTimeField()
    generation_facts = models.JSONField(blank=True, null=True)
    output_schema_version = models.PositiveSmallIntegerField(
        default=1,
        db_default=1,
    )
    observations_en = models.JSONField(blank=True, default=list, db_default=[])
    observations_zh_cn = models.JSONField(
        blank=True,
        default=list,
        db_default=[],
    )
    selected_candidate_ids = models.JSONField(
        blank=True,
        default=list,
        db_default=[],
    )
    claims = models.JSONField(blank=True, default=list, db_default=[])
    latest_checked_source_cycle_id = models.CharField(
        max_length=128, blank=True, default=""
    )
    latest_checked_as_of = models.DateTimeField(blank=True, null=True)
    latest_checked_at = models.DateTimeField(blank=True, null=True)
    latest_checked_facts = models.JSONField(blank=True, null=True)
    narrative_type = models.CharField(max_length=32, blank=True, default="")
    coverage_state = models.CharField(max_length=32, blank=True, default="")

    primary_brand = models.ForeignKey(
        Brand,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="+",
        db_column="primary_brand_id",
        to_field="nickname",
    )
    secondary_brand = models.ForeignKey(
        Brand,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="+",
        db_column="secondary_brand_id",
        to_field="nickname",
    )
    primary_brand_key = models.CharField(max_length=64, blank=True, default="")
    primary_brand_name_en = models.TextField(blank=True, default="")
    primary_brand_name_zh_hans = models.TextField(blank=True, default="")
    secondary_brand_key = models.CharField(max_length=64, blank=True, default="")
    secondary_brand_name_en = models.TextField(blank=True, default="")
    secondary_brand_name_zh_hans = models.TextField(blank=True, default="")

    body_en = models.TextField(blank=True, default="")
    body_zh_hans = models.TextField(blank=True, default="")
    body_zh_cn = models.TextField(blank=True, null=True)
    output_hash = models.CharField(max_length=64, blank=True, default="")
    prompt_version = models.CharField(max_length=64, blank=True, default="")
    provider = models.CharField(max_length=32, blank=True, default="")
    provider_host = models.CharField(max_length=255, blank=True, default="")
    model_name = models.CharField(max_length=128, blank=True, default="")
    llm_model_name = models.CharField(max_length=128, blank=True, null=True)

    call_slot_consumed = models.BooleanField(default=False)
    claim_owner = models.CharField(max_length=128, blank=True, default="")
    claim_fence = models.PositiveIntegerField(default=0)
    claimed_at = models.DateTimeField(blank=True, null=True)
    claim_expires_at = models.DateTimeField(blank=True, null=True)
    transport_started_at = models.DateTimeField(blank=True, null=True)
    transport_completed_at = models.DateTimeField(blank=True, null=True)
    generated_at = models.DateTimeField(blank=True, null=True)
    published_at = models.DateTimeField(blank=True, null=True)
    next_attempt_at = models.DateTimeField(blank=True, null=True)
    consecutive_failures = models.PositiveIntegerField(default=0, db_default=0)
    error_code = models.CharField(max_length=64, blank=True, default="")
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    latency_ms = models.PositiveIntegerField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "trend_narratives"
        constraints = [
            models.UniqueConstraint(
                fields=["source_cycle_id", "window_days"],
                name="uq_tnv_source_window",
            ),
            models.UniqueConstraint(
                fields=["window_days"],
                condition=models.Q(is_current=True),
                name="uq_tnv_current_window",
            ),
            models.CheckConstraint(
                condition=models.Q(window_days__in=[1, 7, 30, 365]),
                name="ck_tnv_window",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    status__in=[
                        "checked",
                        "suppressed",
                        "generating",
                        "abandoned",
                        "failed",
                        "published",
                        "superseded",
                    ]
                ),
                name="ck_tnv_status",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(is_current=False)
                    | models.Q(status="published")
                ),
                name="ck_tnv_current_published",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        call_slot_consumed=False,
                        status__in=["checked", "suppressed"],
                    )
                    | models.Q(
                        call_slot_consumed=True,
                        status__in=[
                            "generating",
                            "abandoned",
                            "failed",
                            "published",
                            "superseded",
                        ],
                    )
                ),
                name="ck_tnv_slot_status",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        call_slot_consumed=False,
                        claim_owner="",
                        claim_fence=0,
                        claimed_at__isnull=True,
                        claim_expires_at__isnull=True,
                    )
                    | models.Q(
                        call_slot_consumed=True,
                        claim_owner__gt="",
                        claim_fence__gt=0,
                        claimed_at__isnull=False,
                        claim_expires_at__isnull=False,
                    )
                ),
                name="ck_tnv_claim_shape",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(claimed_at__isnull=True)
                    | models.Q(claim_expires_at__gt=models.F("claimed_at"))
                ),
                name="ck_tnv_claim_order",
            ),
            models.CheckConstraint(
                condition=(
                    ~models.Q(status__in=["failed", "abandoned"])
                    | models.Q(error_code__gt="")
                ),
                name="ck_tnv_terminal_error",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        status__in=["published", "superseded"],
                        body_en__gt="",
                        body_zh_hans__gt="",
                        output_hash__gt="",
                        primary_brand_key__gt="",
                        primary_brand_name_en__gt="",
                        primary_brand_name_zh_hans__gt="",
                        generated_at__isnull=False,
                        published_at__isnull=False,
                    )
                    | models.Q(
                        status__in=[
                            "checked",
                            "suppressed",
                            "generating",
                            "abandoned",
                            "failed",
                        ],
                        body_en="",
                        body_zh_hans="",
                        output_hash="",
                        generated_at__isnull=True,
                        published_at__isnull=True,
                    )
                ),
                name="ck_tnv_output_shape",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(transport_started_at__isnull=True)
                    | models.Q(
                        call_slot_consumed=True,
                        transport_started_at__gte=models.F("claimed_at"),
                    )
                ),
                name="ck_tnv_transport_start",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(transport_completed_at__isnull=True)
                    | models.Q(
                        transport_started_at__isnull=False,
                        transport_completed_at__gte=models.F(
                            "transport_started_at"
                        ),
                    )
                ),
                name="ck_tnv_transport_finish",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(generated_at__isnull=True)
                    | models.Q(
                        transport_completed_at__isnull=False,
                        generated_at__gte=models.F("transport_completed_at"),
                    )
                ),
                name="ck_tnv_generated_order",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(published_at__isnull=True)
                    | models.Q(published_at__gte=models.F("generated_at"))
                ),
                name="ck_tnv_published_order",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        latest_checked_source_cycle_id="",
                        latest_checked_as_of__isnull=True,
                        latest_checked_at__isnull=True,
                        latest_checked_facts__isnull=True,
                    )
                    | models.Q(
                        latest_checked_source_cycle_id__gt="",
                        latest_checked_as_of__isnull=False,
                        latest_checked_at__isnull=False,
                        latest_checked_facts__isnull=False,
                    )
                ),
                name="ck_tnv_check_shape",
            ),
        ]
        indexes = [
            models.Index(
                fields=["window_days", "semantic_fingerprint"],
                name="idx_tnv_window_fingerprint",
            ),
            models.Index(
                fields=["window_days", "facts_as_of"],
                name="idx_tnv_window_facts",
            ),
            models.Index(
                fields=["status", "next_attempt_at"],
                name="idx_tnv_status_retry",
            ),
            models.Index(
                fields=["window_days", "-created_at"],
                name="idx_tnv_window_created",
            ),
        ]

    @property
    def resolved_body_zh_cn(self) -> str:
        """Read canonical Chinese copy with rolling-deploy fallback."""
        return self.body_zh_cn if self.body_zh_cn is not None else self.body_zh_hans

    @property
    def resolved_llm_model_name(self) -> str:
        """Read canonical model provenance with rolling-deploy fallback."""
        return (
            self.llm_model_name
            if self.llm_model_name is not None
            else self.model_name
        )


class OriginalContentRun(models.Model):
    """Immutable all-brand facts cutoff for one source-cycle/window pair."""

    class Status(models.TextChoices):
        PREPARING = "preparing", "Preparing"
        SUSPENDED = "suspended", "Suspended"
        TERMINAL = "terminal", "Terminal"
        ACTIVE = "active", "Active"
        SUPERSEDED = "superseded", "Superseded"

    source_cycle_id = models.CharField(max_length=128)
    cycle_started_at = models.DateTimeField(null=True, blank=True)
    discovery_state = models.CharField(max_length=16, null=True, blank=True,
        choices=[(value, value) for value in ("pending", "complete", "failed")])
    window_days = models.PositiveSmallIntegerField(null=True, blank=True)
    facts_as_of = models.DateTimeField()
    packet_schema_version = models.PositiveSmallIntegerField()
    snapshot = models.JSONField()
    workflow_key = models.CharField(max_length=80, null=True, blank=True)
    workflow_version = models.CharField(max_length=64, blank=True, default="")
    scope_key = models.CharField(max_length=160, null=True, blank=True)
    interval = models.DateTimeField(null=True, blank=True)
    config_snapshot = models.JSONField(default=dict)
    decisions = models.JSONField(default=dict)
    outcome = models.JSONField(default=dict)
    execution_state = models.CharField(max_length=16, default="preparing")
    fence = models.PositiveIntegerField(default=1)
    claim_owner = models.CharField(max_length=128, blank=True, default="")
    lease_until = models.DateTimeField(null=True, blank=True)
    brand_manifest = models.JSONField(default=list, db_default=[])
    batch_manifest = models.JSONField(default=list, db_default=[])
    internal_order = models.JSONField(default=list, db_default=[])
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.PREPARING
    )
    suspension_reason = models.CharField(max_length=64, blank=True, default="")
    activated_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "original_content_runs"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(discovery_state__isnull=True)
                | models.Q(discovery_state__in=["pending", "complete", "failed"],
                           cycle_started_at__isnull=False),
                name="ck_oc_run_discovery_state",
            ),
            models.UniqueConstraint(
                fields=["source_cycle_id", "window_days"],
                name="uq_tnr_source_window",
            ),
            models.UniqueConstraint(fields=["source_cycle_id", "scope_key", "workflow_key"], name="uq_oc_run_cycle_scope"),
            models.UniqueConstraint(fields=["scope_key", "interval"], condition=models.Q(interval__isnull=False), name="uq_oc_run_interval"),
            models.UniqueConstraint(fields=["scope_key", "workflow_key"], condition=models.Q(workflow_key="reservation-carryforward"), name="uq_oc_carryforward"),
            models.CheckConstraint(
                condition=models.Q(window_days__in=[1, 7, 30, 365]),
                name="ck_tnr_window",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    status__in=[
                        "preparing",
                        "suspended",
                        "terminal",
                        "active",
                        "superseded",
                    ]
                ),
                name="ck_tnr_status",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(status__in=["active", "superseded"], activated_at__isnull=False)
                    | models.Q(
                        status__in=["preparing", "suspended", "terminal"],
                        activated_at__isnull=True,
                    )
                ),
                name="ck_tnr_activation_shape",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(status="suspended", suspension_reason__gt="")
                    | ~models.Q(status="suspended")
                ),
                name="ck_tnr_suspension_reason",
            ),
        ]
        indexes = [
            models.Index(
                fields=["window_days", "facts_as_of"],
                name="idx_tnr_window_facts",
            ),
            models.Index(fields=["status", "created_at"], name="idx_tnr_status_created"),
        ]


TrendNarrativeRun = OriginalContentRun  # Python compatibility; no duplicate model/table.


class TrendNarrativeWorkSlot(models.Model):
    """One active envelope and at most one newer queued cutoff per window."""

    window_days = models.PositiveSmallIntegerField(primary_key=True)
    active_source_cycle_id = models.CharField(max_length=128, blank=True, default="")
    active_facts_as_of = models.DateTimeField(blank=True, null=True)
    active_run = models.ForeignKey(
        TrendNarrativeRun,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="work_slots",
    )
    snapshot_claim_owner = models.CharField(max_length=128, blank=True, default="")
    snapshot_claim_fence = models.PositiveIntegerField(default=0)
    snapshot_claimed_at = models.DateTimeField(blank=True, null=True)
    snapshot_claim_expires_at = models.DateTimeField(blank=True, null=True)
    queued_source_cycle_id = models.CharField(max_length=128, blank=True, default="")
    queued_facts_as_of = models.DateTimeField(blank=True, null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "trend_narrative_work_slots"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(window_days__in=[1, 7, 30, 365]),
                name="ck_tnws_window",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        active_source_cycle_id="",
                        active_facts_as_of__isnull=True,
                        active_run__isnull=True,
                        snapshot_claim_owner="",
                        snapshot_claim_fence=0,
                        snapshot_claimed_at__isnull=True,
                        snapshot_claim_expires_at__isnull=True,
                    )
                    | models.Q(
                        active_source_cycle_id__gt="",
                        active_facts_as_of__isnull=False,
                    )
                ),
                name="ck_tnws_active_shape",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        snapshot_claim_owner="",
                        snapshot_claim_fence=0,
                        snapshot_claimed_at__isnull=True,
                        snapshot_claim_expires_at__isnull=True,
                    )
                    | models.Q(
                        snapshot_claim_owner__gt="",
                        snapshot_claim_fence__gt=0,
                        snapshot_claimed_at__isnull=False,
                        snapshot_claim_expires_at__gt=models.F(
                            "snapshot_claimed_at"
                        ),
                    )
                ),
                name="ck_tnws_snapshot_claim",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        queued_source_cycle_id="", queued_facts_as_of__isnull=True
                    )
                    | models.Q(
                        queued_source_cycle_id__gt="",
                        queued_facts_as_of__isnull=False,
                    )
                ),
                name="ck_tnws_queued_shape",
            ),
        ]


class OriginalContentSelection(models.Model):
    """The one monotonic visible cutoff for a supported time window."""

    id = models.BigAutoField(primary_key=True)
    window_days = models.PositiveSmallIntegerField(null=True, blank=True, unique=True)
    scope_key = models.CharField(max_length=160, null=True, blank=True, unique=True)
    run = models.ForeignKey(
        TrendNarrativeRun,
        on_delete=models.PROTECT,
        null=True, blank=True,
        related_name="visible_pointers",
    )
    text = models.ForeignKey("OriginalContentText", on_delete=models.PROTECT, null=True, blank=True, related_name="selected_by")
    facts_as_of = models.DateTimeField()
    activated_at = models.DateTimeField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "original_content_selections"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(window_days__in=[1, 7, 30, 365]),
                name="ck_tnvr_window",
            ),
            models.CheckConstraint(
                condition=(models.Q(run__isnull=False, text__isnull=True, window_days__isnull=False)
                           | models.Q(run__isnull=True, text__isnull=False, window_days__isnull=True)),
                name="ck_oc_selection_shape",
            ),
        ]


TrendNarrativeVisibleRun = OriginalContentSelection


class TrendNarrativeDemand(models.Model):
    """Coalesced demand for one brand/window headline projection."""

    class Reason(models.TextChoices):
        VISIBLE = "visible", "Visible"
        PREWARM = "prewarm", "Prewarm"
        OPERATOR = "operator", "Operator"

    class State(models.TextChoices):
        PENDING = "pending", "Pending"
        SCHEDULED = "scheduled", "Scheduled"
        SATISFIED = "satisfied", "Satisfied"
        SUPPRESSED = "suppressed", "Suppressed"
        FAILED = "failed", "Failed"

    brand = models.ForeignKey(
        Brand,
        on_delete=models.CASCADE,
        related_name="trend_narrative_demands",
        db_column="brand_id",
        to_field="nickname",
    )
    window_days = models.PositiveSmallIntegerField()
    target_contract_version = models.CharField(max_length=64)
    target_prompt_version = models.CharField(max_length=255)
    target_model = models.CharField(max_length=128)
    demand_reason = models.CharField(max_length=16, choices=Reason.choices)
    priority = models.PositiveSmallIntegerField(default=10)
    request_count = models.PositiveIntegerField(default=1)
    last_enqueued_request_count = models.PositiveIntegerField(default=0)
    operator_request_count = models.PositiveIntegerField(default=0)
    last_enqueued_operator_request_count = models.PositiveIntegerField(default=0)
    first_requested_at = models.DateTimeField()
    last_requested_at = models.DateTimeField()
    hot_until = models.DateTimeField()
    is_pinned = models.BooleanField(default=False)
    last_material_input_fingerprint = models.CharField(
        max_length=64, blank=True, default=""
    )
    last_enqueued_at = models.DateTimeField(blank=True, null=True)
    last_satisfied_at = models.DateTimeField(blank=True, null=True)
    last_decision_reason = models.CharField(max_length=64, blank=True, default="")
    suppression_count = models.PositiveIntegerField(default=0)
    state = models.CharField(
        max_length=16, choices=State.choices, default=State.PENDING
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "trend_narrative_demands"
        constraints = [
            models.UniqueConstraint(
                fields=["brand", "window_days"], name="uq_tnd_brand_window"
            ),
            models.CheckConstraint(
                condition=models.Q(window_days__in=[1, 7, 30, 365]),
                name="ck_tnd_window",
            ),
            models.CheckConstraint(
                condition=models.Q(priority__gte=1, priority__lte=100),
                name="ck_tnd_priority",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    last_requested_at__gte=models.F("first_requested_at")
                ),
                name="ck_tnd_request_order",
            ),
            models.CheckConstraint(
                condition=models.Q(hot_until__gte=models.F("last_requested_at")),
                name="ck_tnd_hot_order",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    last_enqueued_request_count__lte=models.F("request_count")
                ),
                name="ck_tnd_enqueued_count",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    last_enqueued_operator_request_count__lte=models.F(
                        "operator_request_count"
                    )
                ),
                name="ck_tnd_operator_count",
            ),
        ]
        indexes = [
            models.Index(
                fields=["window_days", "state", "hot_until"],
                name="idx_tnd_window_due",
            ),
            models.Index(
                fields=["state", "-priority"], name="idx_tnd_state_priority"
            ),
        ]


class ProviderBatch(models.Model):
    """One resumable provider group; model-call charges live on its children."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    source_collection_job = models.ForeignKey(
        "CollectionJob", on_delete=models.PROTECT, related_name="provider_batches",
    )
    group_key = models.CharField(max_length=128)
    transport = models.CharField(max_length=16)
    stage = models.CharField(max_length=64, default="enrichment")
    source_definition_hash = models.CharField(max_length=64)
    cohort_hash = models.CharField(max_length=64)
    manifest_hash = models.CharField(max_length=64)
    provider = models.CharField(max_length=80)
    model = models.CharField(max_length=160)
    endpoint = models.CharField(max_length=128)
    request_profile = models.CharField(max_length=80)
    policy = models.JSONField(default=dict)
    state = models.CharField(max_length=24, default="registered")
    input_file_id = models.CharField(max_length=256, blank=True, default="")
    output_file_id = models.CharField(max_length=256, blank=True, default="")
    error_file_id = models.CharField(max_length=256, blank=True, default="")
    provider_batch_id = models.CharField(max_length=256, blank=True, default="")
    provider_status = models.CharField(max_length=32, blank=True, default="")
    control_requests = models.PositiveIntegerField(default=0)
    control_evidence = models.JSONField(default=list)
    request_count = models.PositiveIntegerField(default=0)
    imported_count = models.PositiveIntegerField(default=0)
    import_cursor = models.CharField(max_length=256, blank=True, default="")
    error_code = models.CharField(max_length=64, blank=True, default="")
    deadline_at = models.DateTimeField()
    next_poll_at = models.DateTimeField(null=True, blank=True)
    claim_owner = models.CharField(max_length=128, blank=True, default="")
    claim_fence = models.PositiveIntegerField(default=0)
    claimed_at = models.DateTimeField(null=True, blank=True)
    claim_expires_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "provider_batches"
        indexes = [
            models.Index(fields=["source_collection_job", "state"], name="idx_batch_job_state"),
            models.Index(fields=["state", "next_poll_at"], name="idx_batch_poll_due"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["source_collection_job", "group_key"], name="uq_batch_job_group"),
            models.UniqueConstraint(fields=["source_collection_job", "model"], condition=models.Q(transport="batch", state__in=["registered", "uploading", "uploaded", "submitting", "waiting", "ambiguous", "importing"]), name="uq_batch_active_job_model"),
            models.UniqueConstraint(fields=["provider", "provider_batch_id"], condition=models.Q(provider_batch_id__gt=""), name="uq_batch_remote_identity"),
            models.CheckConstraint(condition=models.Q(transport__in=["batch", "direct"]), name="ck_batch_transport"),
            models.CheckConstraint(condition=models.Q(transport="batch") | models.Q(input_file_id="", output_file_id="", error_file_id="", provider_batch_id=""), name="ck_batch_direct_ids"),
            models.CheckConstraint(condition=models.Q(state__in=["registered", "uploading", "uploaded", "submitting", "waiting", "ambiguous", "importing", "completed", "failed", "cancelled"]), name="ck_batch_state"),
            models.CheckConstraint(condition=models.Q(source_definition_hash__regex=r"^[0-9a-f]{64}$", cohort_hash__regex=r"^[0-9a-f]{64}$", manifest_hash__regex=r"^[0-9a-f]{64}$"), name="ck_batch_hashes"),
            models.CheckConstraint(condition=models.Q(claimed_at__isnull=True, claim_expires_at__isnull=True, claim_owner="", claim_fence=0) | models.Q(claimed_at__isnull=False, claim_expires_at__gt=models.F("claimed_at"), claim_owner__gt="", claim_fence__gt=0), name="ck_batch_claim_shape"),
        ]


class OriginalContentCall(models.Model):
    """One paid model request owned by an authored run or collection batch."""

    class Stage(models.TextChoices):
        RANK = "rank", "Rank"
        EDITOR = "editor", "Editor"
        CRITIC = "critic", "Critic"

    class State(models.TextChoices):
        RESERVED = "reserved", "Reserved"
        SENT = "sent", "Sent"
        COMPLETED = "completed", "Completed"
        AMBIGUOUS = "ambiguous", "Ambiguous"
        FAILED = "failed", "Failed"

    run = models.ForeignKey(
        TrendNarrativeRun,
        on_delete=models.PROTECT,
        related_name="provider_calls",
        null=True, blank=True,
    )
    provider_batch = models.ForeignKey(
        ProviderBatch, null=True, blank=True, on_delete=models.PROTECT,
        related_name="calls",
    )
    member_post_ids = ArrayField(models.CharField(max_length=128), size=20, default=list, db_default=[])
    import_state = models.CharField(max_length=24, default="not_applicable", db_default="not_applicable")
    import_evidence = models.JSONField(default=dict, db_default={})
    stage = models.CharField(max_length=200)
    batch_key = models.CharField(max_length=200, blank=True, default="")
    request_identity = models.CharField(max_length=128)
    request_hash = models.CharField(max_length=64, null=True, blank=True)
    workflow_key = models.CharField(max_length=80, null=True, blank=True)
    workflow_version = models.CharField(max_length=64, blank=True, default="")
    kind = models.CharField(max_length=16, default="text")
    provider = models.CharField(max_length=80, blank=True, default="")
    model = models.CharField(max_length=160, blank=True, default="")
    budget_scope = models.CharField(max_length=80, default="headlines")
    budget_day = models.DateField(null=True, blank=True)
    reserved_usd = models.DecimalField(max_digits=12, decimal_places=6, default=0)
    actual_usd = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True)
    provenance = models.JSONField(default=dict)
    legacy_import = models.BooleanField(default=False)
    response_hash = models.CharField(max_length=64, blank=True, default="")
    request_packet = models.JSONField(blank=True, null=True)
    response_payload = models.JSONField(blank=True, null=True)
    state = models.CharField(max_length=16, choices=State.choices, default=State.RESERVED)
    claim_owner = models.CharField(max_length=128, blank=True, default="")
    claim_fence = models.PositiveIntegerField(default=0)
    claimed_at = models.DateTimeField(blank=True, null=True)
    claim_expires_at = models.DateTimeField(blank=True, null=True)
    reserved_at = models.DateTimeField()
    sent_at = models.DateTimeField(blank=True, null=True)
    completed_at = models.DateTimeField(blank=True, null=True)
    error_code = models.CharField(max_length=64, blank=True, default="")
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    latency_ms = models.PositiveIntegerField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "original_content_calls"
        constraints = [
            models.CheckConstraint(condition=models.Q(run__isnull=False, provider_batch__isnull=True) | models.Q(run__isnull=True, provider_batch__isnull=False), name="ck_oc_call_owner"),
            models.CheckConstraint(condition=models.Q(provider_batch__isnull=True, member_post_ids__len=0, import_state="not_applicable") | models.Q(provider_batch__isnull=False, kind="text", member_post_ids__len__gte=1, member_post_ids__len__lte=20, import_state__in=["pending", "applied", "stale", "error"]), name="ck_oc_call_members"),
            models.UniqueConstraint(fields=["provider_batch", "stage", "batch_key"], condition=models.Q(provider_batch__isnull=False), name="uq_oc_batch_stage_request"),
            models.UniqueConstraint(
                fields=["run", "stage", "batch_key"],
                name="uq_tnpc_run_stage_batch",
            ),
            models.UniqueConstraint(
                fields=["request_identity"], name="uq_tnpc_request_identity"
            ),
            models.CheckConstraint(condition=models.Q(stage__gt=""), name="ck_oc_call_stage"),
            models.CheckConstraint(condition=models.Q(reserved_usd__gte=0), name="ck_oc_reservation"),
            models.CheckConstraint(condition=models.Q(kind__in=["text", "media"]), name="ck_oc_call_kind"),
            models.UniqueConstraint(fields=["stage"], condition=models.Q(kind="media"), name="uq_oc_media_stage"),
            models.CheckConstraint(condition=models.Q(legacy_import=True) | models.Q(request_hash__isnull=False, request_hash__gt=""), name="ck_oc_request_hash"),
            models.CheckConstraint(
                condition=models.Q(
                    state__in=["reserved", "sent", "completed", "ambiguous", "failed"]
                ),
                name="ck_tnpc_state",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(claimed_at__isnull=True, claim_expires_at__isnull=True, claim_owner="", claim_fence=0)
                    | models.Q(claimed_at__isnull=False, claim_expires_at__gt=models.F("claimed_at"), claim_owner__gt="", claim_fence__gt=0)
                ),
                name="ck_tnpc_claim_shape",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(legacy_import=True)
                    | models.Q(sent_at__isnull=True, state="reserved")
                    | models.Q(sent_at__isnull=True, state="failed", error_code__startswith="pre_send:")
                    | models.Q(sent_at__isnull=False, state__in=["sent", "completed", "ambiguous", "failed"])
                ),
                name="ck_tnpc_sent_shape",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(legacy_import=True)
                    | models.Q(completed_at__isnull=True, state__in=["reserved", "sent", "ambiguous", "failed"])
                    | models.Q(completed_at__isnull=False, state="completed", response_hash__gt="")
                ),
                name="ck_tnpc_completed_shape",
            ),
        ]
        indexes = [
            GinIndex(fields=["member_post_ids"], name="idx_oc_call_post_members"),
            models.Index(fields=["state", "claim_expires_at"], name="idx_tnpc_claim_due"),
            models.Index(fields=["run", "stage"], name="idx_tnpc_run_stage"),
            models.Index(fields=["budget_scope", "budget_day"], name="idx_oc_call_budget"),
        ]


TrendNarrativeProviderCall = OriginalContentCall


class OriginalContent(models.Model):
    """One immutable prepared outcome for a brand within a run."""

    class Status(models.TextChoices):
        PREPARED = "prepared", "Prepared"
        APPROVED = "approved", "Approved"
        HELD = "held", "Held"
        UNAVAILABLE = "unavailable", "Unavailable"
        NO_CONTENT = "no_content", "No content"
        DATA_QUALITY_UNAVAILABLE = "data_quality_unavailable", "Data quality unavailable"

    class CriticDecision(models.TextChoices):
        APPROVE = "approve", "Approve"
        REPAIR = "repair", "Repair"
        HOLD = "hold", "Hold"

    class NarrativeKind(models.TextChoices):
        EVENT_LED = "event_led", "Event led"
        CONTENT_SHIFT = "content_shift", "Content shift"
        MIX_SHIFT = "mix_shift", "Mix shift"
        QUIET_CONTEXT = "quiet_context", "Quiet context"

    class Confidence(models.TextChoices):
        HIGH = "high", "High"
        MEDIUM = "medium", "Medium"
        LOW = "low", "Low"

    run = models.ForeignKey(
        TrendNarrativeRun,
        on_delete=models.PROTECT,
        related_name="brand_narratives",
    )
    brand = models.ForeignKey(
        Brand,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="+",
        db_column="brand_id",
        to_field="nickname",
    )
    brand_key_snapshot = models.CharField(max_length=64)
    workflow_key = models.CharField(max_length=80, null=True, blank=True)
    output_key = models.CharField(max_length=200, null=True, blank=True)
    subject_key = models.CharField(max_length=200, blank=True, default="")
    story_id = models.UUIDField(null=True, blank=True, db_index=True)
    development = models.ForeignKey("EditorialStory", null=True, blank=True,
        on_delete=models.PROTECT, related_name="content_considerations")
    source_locale = models.ForeignKey(Locale, null=True, blank=True,
        on_delete=models.PROTECT, related_name="content_considerations")
    editorial_group = models.CharField(max_length=16, null=True, blank=True,
        choices=[("giant", "Giant"), ("rest", "Rest")])
    consideration_state = models.CharField(max_length=16, null=True, blank=True,
        choices=[(value, value) for value in (
            "pending", "selected", "passed_over", "kept", "ineligible", "no_story")])
    consideration_reason = models.TextField(blank=True, default="", db_default="")
    appearance_kind = models.CharField(max_length=24, null=True, blank=True,
        choices=[(value, value) for value in (
            "semantic_shortlist", "memory_only", "keyword_only", "release", "personalized_trend")])
    discovery_call = models.ForeignKey(OriginalContentCall, null=True, blank=True,
        on_delete=models.PROTECT, related_name="discovered_considerations")
    decision_call = models.ForeignKey(OriginalContentCall, null=True, blank=True,
        on_delete=models.PROTECT, related_name="decided_considerations")
    shortlist_position = models.PositiveSmallIntegerField(null=True, blank=True)
    revision = models.PositiveIntegerField(default=1)
    occurred_at = models.DateTimeField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    importance = models.FloatField(null=True, blank=True)
    fingerprint = models.CharField(max_length=64, blank=True, default="")
    provenance = models.JSONField(default=dict)
    selection = models.JSONField(default=dict)
    status = models.CharField(max_length=32, choices=Status.choices)
    headline_en = models.TextField(blank=True, default="")
    headline_zh_cn = models.TextField(blank=True, default="")
    secondary_en = models.TextField(blank=True, default="")
    secondary_zh_cn = models.TextField(blank=True, default="")
    critic_decision = models.CharField(
        max_length=16, choices=CriticDecision.choices, blank=True, default=""
    )
    critic_review_state = models.CharField(max_length=16, blank=True, default="")
    critic_reason_codes = models.JSONField(default=list, db_default=[])
    critic_audit_eligible = models.BooleanField(default=False)
    narrative_kind = models.CharField(
        max_length=32, choices=NarrativeKind.choices, blank=True, default=""
    )
    confidence = models.CharField(
        max_length=16, choices=Confidence.choices, blank=True, default=""
    )
    propositions = models.JSONField(default=list, db_default=[])
    events = models.JSONField(default=list, db_default=[])
    cited_fact_ids = models.JSONField(default=list, db_default=[])
    cited_evidence_ids = models.JSONField(default=list, db_default=[])
    selected_evidence_packet = models.JSONField(blank=True, null=True)
    final_critic_payload = models.JSONField(blank=True, null=True)
    verified_at = models.DateTimeField(blank=True, null=True)
    attempted_at = models.DateTimeField()
    error_code = models.CharField(max_length=64, blank=True, default="")
    last_good = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        blank=True,
        null=True,
        related_name="held_successors",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "original_content"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(consideration_state__isnull=True)
                | models.Q(consideration_state__in=[
                    "pending", "selected", "passed_over", "kept", "ineligible", "no_story"]),
                name="ck_oc_consideration_state"),
            models.CheckConstraint(
                condition=models.Q(development__isnull=True)
                | models.Q(story_id__isnull=False, story_id=models.F("development")),
                name="ck_oc_development_identity"),
            models.CheckConstraint(
                condition=models.Q(consideration_state__isnull=True)
                | models.Q(consideration_state="no_story", development__isnull=True,
                           story_id__isnull=True, status="no_content")
                | (models.Q(consideration_state__isnull=False, development__isnull=False)
                   & ~models.Q(consideration_state="no_story")),
                name="ck_oc_consideration_subject"),
            models.CheckConstraint(
                condition=models.Q(consideration_state__isnull=True)
                | models.Q(consideration_state__in=["pending", "ineligible"])
                | models.Q(source_locale__isnull=False, source_locale__in=["en", "ja", "zh-CN"],
                           editorial_group__isnull=False, editorial_group__in=["giant", "rest"]),
                name="ck_oc_consideration_pool"),
            models.CheckConstraint(
                condition=models.Q(editorial_group__isnull=True)
                | models.Q(editorial_group__in=["giant", "rest"]),
                name="ck_oc_editorial_group"),
            models.CheckConstraint(
                condition=models.Q(appearance_kind__isnull=True)
                | models.Q(appearance_kind__in=[
                    "semantic_shortlist", "memory_only", "keyword_only", "release", "personalized_trend"]),
                name="ck_oc_appearance_kind"),
            models.CheckConstraint(
                condition=models.Q(shortlist_position__isnull=True)
                | models.Q(shortlist_position__gte=1), name="ck_oc_shortlist_position"),
            models.CheckConstraint(
                condition=models.Q(consideration_state__isnull=True)
                | models.Q(consideration_state="selected")
                | (models.Q(published_at__isnull=True, verified_at__isnull=True)
                   & ~models.Q(status="approved")),
                name="ck_oc_consideration_unpublished"),
            models.UniqueConstraint(fields=["run", "development"],
                condition=models.Q(consideration_state__isnull=False, development__isnull=False),
                name="uq_oc_run_development"),
            models.UniqueConstraint(fields=["run", "source_locale", "editorial_group"],
                condition=models.Q(consideration_state__in=["selected", "kept", "no_story"]),
                name="uq_oc_run_pool_lead"),
            models.UniqueConstraint(
                fields=["run", "workflow_key", "output_key"],
                name="uq_oc_run_output",
            ),
            models.UniqueConstraint(fields=["run", "brand_key_snapshot"], condition=models.Q(workflow_key__isnull=True) | models.Q(workflow_key="brand-window"), name="uq_oc_trend_brand"),
            models.CheckConstraint(condition=models.Q(importance__isnull=True) | models.Q(importance__gte=0, importance__lte=100), name="ck_oc_importance"),
            models.CheckConstraint(
                condition=models.Q(
                    status__in=["prepared", "approved", "held", "unavailable", "no_content", "data_quality_unavailable"]
                ),
                name="ck_btn_status",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(status="prepared", verified_at__isnull=True)
                    | (models.Q(status="approved", verified_at__isnull=False)
                       & ((models.Q(workflow_key__isnull=True) | models.Q(workflow_key="brand-window"))
                          & models.Q(headline_en__gt="", headline_zh_cn__gt="", secondary_en__gt="", secondary_zh_cn__gt="")
                          | (models.Q(workflow_key__isnull=False, workflow_key__gt="") & ~models.Q(workflow_key="brand-window"))))
                    | models.Q(status__in=["held", "unavailable", "no_content", "data_quality_unavailable"])
                ),
                name="ck_btn_output_shape",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(status="held", last_good__isnull=False)
                    | ~models.Q(status="held")
                ),
                name="ck_btn_held_last_good",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    critic_decision__in=["", "approve", "repair", "hold"]
                ),
                name="ck_btn_critic_decision",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    critic_review_state__in=["", "bypassed", "reviewed"]
                ),
                name="ck_btn_critic_review_state",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    narrative_kind__in=[
                        "",
                        "event_led",
                        "content_shift",
                        "mix_shift",
                        "quiet_context",
                    ]
                ),
                name="ck_btn_narrative_kind",
            ),
            models.CheckConstraint(
                condition=models.Q(confidence__in=["", "high", "medium", "low"]),
                name="ck_btn_confidence",
            ),
        ]
        indexes = [
            models.Index(fields=["brand_key_snapshot", "-attempted_at"], name="idx_btn_brand_attempt"),
            models.Index(fields=["development", "-attempted_at"],
                         condition=models.Q(consideration_state__isnull=False),
                         name="idx_oc_development_history"),
            models.Index(fields=["source_locale", "editorial_group", "-attempted_at"],
                         condition=models.Q(consideration_state__isnull=False),
                         name="idx_oc_pool_history"),
            models.Index(fields=["run", "status"], name="idx_btn_run_status"),
            models.Index(fields=["subject_key", "workflow_key", "-published_at", "id"], name="idx_oc_subject_history"),
            models.Index(fields=["workflow_key", "-published_at"], name="idx_oc_workflow_feed"),
        ]


BrandTrendNarrative = OriginalContent


class OriginalContentText(models.Model):
    """Locale-complete text bundle for a versioned brand narrative."""

    narrative = models.ForeignKey(
        BrandTrendNarrative,
        on_delete=models.CASCADE,
        related_name="localized_texts",
    )
    locale = models.CharField(max_length=8)
    headline = models.TextField()
    secondary = models.TextField()
    body = models.TextField(blank=True, default="")
    public_id = models.UUIDField(null=True, blank=True, unique=True)
    producing_call = models.ForeignKey(OriginalContentCall, on_delete=models.PROTECT, null=True, blank=True, related_name="produced_texts")
    provenance = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def content(self):
        return self.narrative

    @property
    def byline(self):
        return self.secondary

    class Meta:
        db_table = "original_content_texts"
        constraints = [
            models.UniqueConstraint(
                fields=["narrative", "locale"],
                name="uq_brand_trend_narrative_locale",
            ),
            models.CheckConstraint(
                condition=models.Q(locale__in=["en", "zh-cn", "ja"]),
                name="ck_brand_trend_narrative_locale",
            ),
            models.CheckConstraint(
                condition=~models.Q(headline="") & ~models.Q(secondary=""),
                name="ck_brand_trend_narrative_text",
            ),
        ]


BrandTrendNarrativeText = OriginalContentText


class OriginalContentSource(models.Model):
    """A frozen citation or a source considered for authored output."""

    text = models.ForeignKey(OriginalContentText, null=True, on_delete=models.CASCADE, related_name="sources")
    content = models.ForeignKey(OriginalContent, null=True, on_delete=models.CASCADE,
                               related_name="consideration_sources")
    snapshot_run = models.ForeignKey(OriginalContentRun, null=True, db_index=False,
                                    on_delete=models.PROTECT, related_name="frozen_source_uses")
    usage = models.CharField(max_length=16, default="citation", db_default="citation",
        choices=[(value, value) for value in ("citation", "consideration", "background")])
    post = models.ForeignKey(Post, null=True, on_delete=models.PROTECT, related_name="original_content_citations")
    dossier_source = models.ForeignKey("EventDossierSource", null=True,
        on_delete=models.PROTECT, related_name="original_content_memberships")
    position = models.PositiveSmallIntegerField()
    url_snapshot = models.CharField(max_length=4096)
    author_label_snapshot = models.TextField(blank=True, default="")
    source_hash = models.CharField(max_length=64, null=True, blank=True)
    hash_basis = models.CharField(max_length=24)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "original_content_sources"
        ordering = ["position"]
        indexes: ClassVar[list] = [models.Index(fields=["snapshot_run"], condition=models.Q(snapshot_run__isnull=False),
                                name="idx_oc_source_snapshot")]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(text__isnull=False, content__isnull=True, usage="citation")
                | models.Q(text__isnull=True, content__isnull=False,
                           usage__in=["consideration", "background"]),
                name="ck_oc_source_owner_usage"),
            models.CheckConstraint(
                condition=models.Q(post__isnull=False, dossier_source__isnull=True)
                | models.Q(post__isnull=True, dossier_source__isnull=False),
                name="ck_oc_source_identity"),
            models.UniqueConstraint(fields=["content", "post"],
                condition=models.Q(content__isnull=False, post__isnull=False),
                name="uq_oc_considered_post"),
            models.UniqueConstraint(fields=["content", "dossier_source"],
                condition=models.Q(content__isnull=False, dossier_source__isnull=False),
                name="uq_oc_considered_dossier_source"),
            models.UniqueConstraint(fields=["text", "dossier_source"],
                condition=models.Q(dossier_source__isnull=False), name="uq_oc_cited_dossier_source"),
            models.UniqueConstraint(fields=["content", "position"],
                condition=models.Q(content__isnull=False), name="uq_oc_considered_position"),
            models.UniqueConstraint(fields=["text", "post"], name="uq_oc_source_post"),
            models.UniqueConstraint(fields=["text", "position"], name="uq_oc_source_position"),
            models.CheckConstraint(condition=~models.Q(url_snapshot=""), name="ck_oc_source_url"),
            models.CheckConstraint(condition=(models.Q(hash_basis="legacy_unavailable", source_hash__isnull=True)
                | models.Q(hash_basis__in=["writing_packet", "legacy_packet"], source_hash__isnull=False, source_hash__gt="")), name="ck_oc_source_hash"),
        ]


class TrendNarrativeSubject(models.Model):
    """One immutable reported identity on a narrative publication."""

    class Position(models.IntegerChoices):
        PRIMARY = 0, "Primary"
        SECONDARY = 1, "Secondary"

    class SupportType(models.TextChoices):
        MEASURED_CANDIDATE = "measured_candidate", "Measured candidate"
        EVIDENCE_ONLY = "evidence_only", "Evidence only"

    class IdentityType(models.TextChoices):
        BRAND = "brand", "Brand"
        PRODUCT = "product", "Product"
        UNRESOLVED = "unresolved", "Unresolved"

    class EntityType(models.TextChoices):
        COMPANY = "company", "Company"
        BRAND = "brand", "Brand"
        PRODUCT = "product", "Product"
        MODEL = "model", "Model"
        ORGANIZATION = "organization", "Organization"

    trend_narrative = models.ForeignKey(
        TrendNarrative,
        on_delete=models.CASCADE,
        related_name="subjects",
        db_column="trend_narrative_id",
    )
    position = models.PositiveSmallIntegerField(choices=Position.choices)
    support_type = models.CharField(
        max_length=32,
        choices=SupportType.choices,
    )
    entity_type = models.CharField(max_length=16, choices=EntityType.choices)
    identity_type = models.CharField(max_length=16, choices=IdentityType.choices)
    brand = models.ForeignKey(
        Brand,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="+",
        db_column="brand_id",
        to_field="nickname",
    )
    product = models.ForeignKey(
        Product,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="+",
        db_column="product_id",
    )
    observed_name = models.TextField(blank=True, default="")
    canonical_key_snapshot = models.TextField(blank=True, default="")
    candidate_id = models.CharField(max_length=192, blank=True, default="")
    evidence_ids = models.JSONField(blank=True, default=list)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "trend_narrative_subjects"
        ordering = ["position", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["trend_narrative", "position"],
                name="uq_tns_narrative_position",
            ),
            models.CheckConstraint(
                condition=models.Q(position__in=[0, 1]),
                name="ck_tns_position",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    entity_type__in=[
                        "company",
                        "brand",
                        "product",
                        "model",
                        "organization",
                    ]
                ),
                name="ck_tns_entity_type",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        identity_type="brand",
                        product__isnull=True,
                        observed_name="",
                        canonical_key_snapshot__gt="",
                    )
                    | models.Q(
                        identity_type="product",
                        brand__isnull=True,
                        observed_name="",
                        canonical_key_snapshot__gt="",
                    )
                    | models.Q(
                        identity_type="unresolved",
                        brand__isnull=True,
                        product__isnull=True,
                        observed_name__gt="",
                        canonical_key_snapshot="",
                    )
                ),
                name="ck_tns_identity_shape",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        support_type="measured_candidate",
                        candidate_id__gt="",
                        evidence_ids=[],
                    )
                    | (
                        models.Q(
                            support_type="evidence_only",
                            candidate_id="",
                        )
                        & ~models.Q(evidence_ids=[])
                    )
                ),
                name="ck_tns_support_shape",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(support_type="measured_candidate")
                    | models.Q(position=1)
                ),
                name="ck_tns_evidence_pos",
            ),
        ]


class TrendNarrativeSubjectLabel(models.Model):
    """One immutable localized name snapshot for a measured subject."""

    subject = models.ForeignKey(
        TrendNarrativeSubject,
        on_delete=models.CASCADE,
        related_name="localized_labels",
    )
    locale = models.ForeignKey(
        Locale, on_delete=models.PROTECT, related_name="trend_subject_labels"
    )
    label_snapshot = models.TextField()

    class Meta:
        db_table = "trend_narrative_subject_labels"
        constraints = [
            models.UniqueConstraint(
                fields=["subject", "locale"], name="uq_tns_label_locale"
            ),
            models.CheckConstraint(
                condition=~models.Q(label_snapshot=""),
                name="ck_tns_label_nonempty",
            ),
        ]


class OriginalContentSubjectLabel(models.Model):
    """One immutable localized primary-subject snapshot for saved content."""

    content = models.ForeignKey(
        OriginalContent,
        on_delete=models.CASCADE,
        related_name="localized_subject_labels",
    )
    locale = models.ForeignKey(
        Locale,
        on_delete=models.PROTECT,
        related_name="original_content_subject_labels",
    )
    label_snapshot = models.TextField()

    class Meta:
        db_table = "original_content_subject_labels"
        constraints = [
            models.UniqueConstraint(
                fields=["content", "locale"], name="uq_ocs_label_locale"
            ),
            models.CheckConstraint(
                condition=~models.Q(label_snapshot=""),
                name="ck_ocs_label_nonempty",
            ),
        ]


class AppliedConfigSnapshot(models.Model):
    artifact = models.TextField(primary_key=True)
    content_hash = models.TextField()
    written_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "_applied_config_snapshot"
DATE_PRECISION_CHOICES = (
    ("day", "Day"),
    ("month", "Month"),
    ("year", "Year"),
    ("unknown", "Unknown"),
)
TEMPORAL_PRECISION_CHOICES = (
    ("datetime", "Date and time"),
    *DATE_PRECISION_CHOICES,
)
REVIEW_STATUS_CHOICES = (
    ("pending", "Pending"),
    ("confirmed", "Confirmed"),
    ("rejected", "Rejected"),
    ("needs_review", "Needs review"),
)
RELATIONSHIP_STATUS_CHOICES = (
    ("current", "Current"),
    ("former", "Former"),
    ("future", "Future"),
    ("unknown", "Unknown"),
)


def _precision_value_condition(
    value_field: str,
    precision_field: str,
    *,
    allow_datetime: bool = False,
) -> models.Q:
    condition = (
        models.Q(
            **{
                f"{value_field}__isnull": True,
                precision_field: "unknown",
            }
        )
        | models.Q(
            **{
                precision_field: "day",
                f"{value_field}__regex": r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$",
            }
        )
        | models.Q(
            **{
                precision_field: "month",
                f"{value_field}__regex": r"^[0-9]{4}-[0-9]{2}$",
            }
        )
        | models.Q(
            **{
                precision_field: "year",
                f"{value_field}__regex": r"^[0-9]{4}$",
            }
        )
    )
    if allow_datetime:
        condition |= models.Q(
            **{
                precision_field: "datetime",
                f"{value_field}__regex": (
                    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T"
                    r"[0-9]{2}:[0-9]{2}(:[0-9]{2}(\.[0-9]+)?)?"
                    r"(Z|[+-][0-9]{2}:[0-9]{2})$"
                ),
            }
        )
    return condition


class Person(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    date_of_birth = models.CharField(max_length=10, blank=True, null=True)
    date_of_birth_precision = models.CharField(
        max_length=16,
        choices=DATE_PRECISION_CHOICES,
        default="unknown",
    )
    sex = models.TextField(blank=True, null=True)
    primary_name = models.ForeignKey(
        "PersonName",
        on_delete=models.SET_NULL,
        related_name="primary_for",
        blank=True,
        null=True,
    )
    english_name = models.ForeignKey(
        "PersonName",
        on_delete=models.SET_NULL,
        related_name="english_for",
        blank=True,
        null=True,
    )
    ethnicity = models.TextField(blank=True, null=True)
    primary_language = models.TextField(blank=True, null=True)
    merged_into = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True,
        related_name="merged_identities",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "people"
        ordering = ["id"]
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(merged_into=models.F("pk")),
                name="ck_person_merge_not_self",
            ),
            models.CheckConstraint(
                condition=_precision_value_condition(
                    "date_of_birth", "date_of_birth_precision"
                ),
                name="ck_people_dob_precision",
            ),
        ]


class PersonIdentityCorrection(models.Model):
    """Append-only operator decision and the exact source rows it affected."""

    request_key = models.CharField(max_length=128, unique=True)
    kind = models.CharField(max_length=24)
    source = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="identity_corrections_from")
    target = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="identity_corrections_to")
    reviewer = models.TextField()
    reason = models.TextField()
    request = models.JSONField(default=dict)
    changes = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "people_identity_corrections"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(kind__in=["merge", "split", "confirm_account"]),
                name="ck_identity_correction_kind",
            ),
            models.CheckConstraint(
                condition=~models.Q(reviewer="") & ~models.Q(reason="") & ~models.Q(request_key=""),
                name="ck_identity_correction_review",
            ),
        ]


class PersonName(models.Model):
    """One spelling of a person's name; equality does not establish identity."""

    person = models.ForeignKey(Person, on_delete=models.CASCADE, related_name="names")
    full_name = models.TextField()
    given_name = models.TextField(blank=True, null=True)
    family_name = models.TextField(blank=True, null=True)
    locale = models.ForeignKey(
        Locale,
        db_column="locale_id",
        on_delete=models.PROTECT,
        related_name="person_names",
    )
    name_type = models.CharField(
        max_length=32, default="professional",
        choices=[("professional", "professional"), ("romanized", "romanized")],
    )
    name_order = models.CharField(max_length=24, default="unknown")
    origin = models.CharField(max_length=24, default="source")
    derived_from = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        related_name="derived_names",
        blank=True,
        null=True,
    )
    review_status = models.CharField(
        max_length=16, choices=[(value, value) for value in ("pending", "confirmed", "rejected")], default="pending"
    )
    review_history = models.JSONField(default=list)
    fingerprint = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "people_names"
        constraints = [
            models.UniqueConstraint(
                fields=["person", "fingerprint"], name="uq_person_name_fingerprint"
            ),
            models.CheckConstraint(
                condition=~models.Q(full_name=""), name="ck_person_name_nonempty"
            ),
            models.CheckConstraint(
                condition=models.Q(name_type__in=["professional", "romanized"]),
                name="ck_person_name_type",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    review_status__in=["pending", "confirmed", "rejected"]
                ),
                name="ck_person_name_review",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    origin__in=["source", "owner", "converted", "generated", "legacy"]
                ),
                name="ck_person_name_origin",
            ),
            models.CheckConstraint(
                condition=~models.Q(derived_from=models.F("pk")),
                name="ck_person_name_not_self",
            ),
        ]


class PersonNameSelection(models.Model):
    """The selected spelling for a person's requested display locale."""

    person = models.ForeignKey(
        Person, on_delete=models.CASCADE, related_name="name_selections"
    )
    display_locale = models.ForeignKey(
        Locale, on_delete=models.PROTECT, related_name="person_name_selections"
    )
    name = models.ForeignKey(
        PersonName, on_delete=models.PROTECT, related_name="display_selections"
    )

    class Meta:
        db_table = "person_name_selections"
        constraints = [
            models.UniqueConstraint(
                fields=["person", "display_locale"],
                name="uq_person_name_selection_locale",
            ),
        ]


class PersonNameEvidence(models.Model):
    name = models.ForeignKey(
        PersonName, on_delete=models.CASCADE, related_name="evidence"
    )
    source_kind = models.CharField(max_length=40)
    source_reference = models.TextField()
    source_text = models.TextField(blank=True, default="")
    supports_fields = models.JSONField(default=list)
    observed_at = models.DateTimeField()
    collection_method = models.CharField(max_length=64)
    review_reason = models.TextField(blank=True, default="")
    evidence_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "people_name_evidence"
        constraints = [
            models.UniqueConstraint(
                fields=["name", "evidence_hash"], name="uq_person_name_evidence"
            ),
            models.CheckConstraint(
                condition=~models.Q(source_reference=""), name="ck_person_name_source"
            ),
        ]


class StaffIntake(models.Model):
    """One immutable source observation; a source key can have several versions."""

    source_key = models.CharField(max_length=512)
    fingerprint = models.CharField(max_length=64)
    person = models.ForeignKey(
        Person,
        on_delete=models.PROTECT,
        related_name="staff_intakes",
        null=True,
        blank=True,
    )
    eligibility = models.CharField(max_length=32)
    payload = models.JSONField(default=dict)
    observed_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "staff_intakes"
        constraints = [
            models.UniqueConstraint(
                fields=["source_key", "fingerprint"], name="uq_staff_intake_version"
            )
        ]


class StaffCollectionWork(models.Model):
    person = models.ForeignKey(
        Person, on_delete=models.CASCADE, related_name="collection_work"
    )
    fingerprint = models.CharField(max_length=64)
    policy_version = models.CharField(max_length=32, default="staff-v1")
    state = models.CharField(max_length=24, default="queued")
    context = models.JSONField(default=dict)
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    lease_token = models.UUIDField(blank=True, null=True)
    lease_expires_at = models.DateTimeField(blank=True, null=True)
    error_category = models.CharField(max_length=64, blank=True, default="")
    result = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "staff_collection_work"
        indexes = [
            models.Index(fields=["state", "next_attempt_at"], name="idx_staff_work_due")
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["person", "fingerprint", "policy_version"],
                name="uq_staff_work_identity",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    state__in=[
                        "queued",
                        "running",
                        "retry_due",
                        "complete",
                        "needs_review",
                        "needs_evidence",
                    ]
                ),
                name="ck_staff_work_state",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        state="running",
                        lease_token__isnull=False,
                        lease_expires_at__isnull=False,
                    )
                    | (
                        ~models.Q(state="running")
                        & models.Q(
                            lease_token__isnull=True, lease_expires_at__isnull=True
                        )
                    )
                ),
                name="ck_staff_work_lease",
            ),
        ]


class StaffProviderRequest(models.Model):
    person = models.ForeignKey(
        Person, on_delete=models.CASCADE, related_name="staff_requests"
    )
    work = models.ForeignKey(
        StaffCollectionWork, on_delete=models.SET_NULL, null=True, blank=True
    )
    provider = models.CharField(max_length=32)
    fingerprint = models.CharField(max_length=64)
    run_id = models.UUIDField()
    parameters = models.JSONField(default=dict)
    state = models.CharField(max_length=24, default="reserved")
    response = models.JSONField(default=dict)
    error_category = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "staff_provider_requests"
        constraints = [
            models.UniqueConstraint(
                fields=["person", "provider", "fingerprint"],
                name="uq_staff_request_identity",
            ),
            models.CheckConstraint(
                condition=models.Q(state__in=["reserved", "complete", "needs_review"]),
                name="ck_staff_request_state",
            ),
        ]


class StaffMediaObject(models.Model):
    sha256 = models.CharField(max_length=64, primary_key=True)
    storage_name = models.TextField()
    media_type = models.CharField(max_length=64)
    byte_size = models.PositiveBigIntegerField()
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "staff_media_objects"


class PersonMedia(models.Model):
    person = models.ForeignKey(Person, on_delete=models.CASCADE, related_name="media")
    media = models.ForeignKey(
        StaffMediaObject,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="attributions",
    )
    fingerprint = models.CharField(max_length=64)
    source_url = models.URLField(max_length=4096)
    original_url = models.URLField(max_length=4096, blank=True, default="")
    source_kind = models.CharField(max_length=40)
    discovery_provider = models.CharField(max_length=64, blank=True, default="")
    kind = models.CharField(max_length=24, default="image")
    availability = models.CharField(max_length=24, default="unfetched")
    source_verified = models.BooleanField(default=False)
    individual_portrait = models.BooleanField(default=False)
    suitability = models.CharField(max_length=24, default="pending")
    reuse_status = models.CharField(max_length=24, default="unknown")
    verification_reason = models.TextField(blank=True, default="")
    evidence = models.JSONField(default=dict)
    review_history = models.JSONField(default=list)
    observed_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "people_media"
        constraints = [
            models.UniqueConstraint(
                fields=["person", "fingerprint"], name="uq_person_media_attribution"
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(source_verified=False) | ~models.Q(verification_reason="")
                ),
                name="ck_media_verification_reason",
            ),
            models.CheckConstraint(
                condition=models.Q(suitability__in=["pending", "approved", "rejected"]),
                name="ck_media_suitability",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    reuse_status__in=["unknown", "permitted", "restricted"]
                ),
                name="ck_media_reuse",
            ),
        ]


class PersonText(models.Model):
    person = models.ForeignKey(Person, on_delete=models.CASCADE, related_name="texts")
    affiliation = models.ForeignKey(
        "PersonBrandAffiliation", on_delete=models.PROTECT, null=True, blank=True,
        related_name="texts",
    )
    origin = models.CharField(max_length=24, default="source")
    derived_from = models.ForeignKey("self", on_delete=models.PROTECT, null=True, blank=True,
                                     related_name="derived_texts")
    review_status = models.CharField(max_length=16, default="pending",
                                    choices=[(value, value) for value in ("pending", "confirmed", "rejected")])
    review_note = models.TextField(blank=True, default="")
    kind = models.CharField(max_length=32)
    language = models.CharField(max_length=35)
    text = models.TextField()
    source_reference = models.TextField()
    version_hash = models.CharField(max_length=64)
    observed_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "people_texts"
        constraints = [
            models.UniqueConstraint(
                fields=["person", "affiliation", "kind", "source_reference", "version_hash"],
                name="uq_person_text_version",
                nulls_distinct=False,
            ),
            models.CheckConstraint(condition=models.Q(origin__in=["source", "translation", "summary", "unknown"]),
                                   name="ck_person_text_origin"),
            models.CheckConstraint(condition=models.Q(review_status__in=["pending", "confirmed", "rejected"]),
                                   name="ck_person_text_review"),
            models.CheckConstraint(condition=~models.Q(kind="title") | models.Q(affiliation__isnull=False),
                                   name="ck_person_title_affiliation"),
        ]


class PersonTextTranslation(models.Model):
    original = models.ForeignKey(
        PersonText, on_delete=models.CASCADE, related_name="translations"
    )
    language = models.CharField(max_length=35)
    text = models.TextField()
    provider = models.CharField(max_length=64)
    model = models.CharField(max_length=128)
    prompt_version = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "people_text_translations"
        constraints = [
            models.UniqueConstraint(
                fields=["original", "language", "provider", "model", "prompt_version"],
                name="uq_person_text_translation",
            )
        ]


class PersonCitizenship(models.Model):
    """One explicitly evidenced country/area citizenship; never inferred from wording."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    person = models.ForeignKey(
        Person, on_delete=models.CASCADE, related_name="citizenships"
    )
    geolocation = models.ForeignKey(
        Geolocation, on_delete=models.PROTECT,
        related_name="person_citizenships", blank=True, null=True,
    )
    is_primary = models.BooleanField(default=False)

    class Meta:
        db_table = "person_citizenships"
        constraints = [
            models.UniqueConstraint(
                fields=["person", "geolocation"], name="uq_person_citizenship_geolocation"
            ),
            models.UniqueConstraint(
                fields=["person"], condition=models.Q(is_primary=True),
                name="uq_person_primary_citizenship",
            ),
        ]


class PersonCitizenshipEvidence(models.Model):
    """An existing versioned PersonText item supporting a citizenship."""

    citizenship = models.ForeignKey(
        PersonCitizenship, on_delete=models.CASCADE, related_name="evidence"
    )
    person_text = models.ForeignKey(
        PersonText, on_delete=models.PROTECT, related_name="citizenship_evidence"
    )

    class Meta:
        db_table = "person_citizenship_evidence"
        constraints = [
            models.UniqueConstraint(
                fields=["citizenship", "person_text"],
                name="uq_person_citizenship_evidence",
            )
        ]

class PersonAccount(models.Model):
    pk = models.CompositePrimaryKey("person", "account")
    person = models.ForeignKey(
        Person,
        on_delete=models.CASCADE,
        related_name="account_links",
        db_column="person_id",
    )
    native_account_id = models.TextField(db_column="author_id", null=True, editable=False)
    account = models.ForeignKey(
        Account,
        on_delete=models.CASCADE,
        related_name="person_links",
        db_column="account_key",
        to_field="account_key",
    )
    is_primary = models.BooleanField(default=False)
    first_observed_at = models.DateTimeField()
    last_observed_at = models.DateTimeField()
    confidence = models.FloatField(blank=True, null=True)
    resolution_status = models.CharField(
        max_length=16,
        choices=REVIEW_STATUS_CHOICES,
        default="pending",
    )
    review_note = models.TextField(blank=True, default="")
    reviewed_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        db_table = "people_accounts"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    resolution_status__in=[
                        value for value, _label in REVIEW_STATUS_CHOICES
                    ]
                ),
                name="ck_people_accounts_resolution",
            ),
            models.CheckConstraint(
                condition=models.Q(last_observed_at__gte=models.F("first_observed_at")),
                name="ck_people_accounts_window",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(confidence__isnull=True)
                    | (models.Q(confidence__gte=0.0) & models.Q(confidence__lte=1.0))
                ),
                name="ck_people_accounts_conf",
            ),
            models.UniqueConstraint(
                fields=["account"],
                condition=models.Q(resolution_status="confirmed"),
                name="uq_people_accounts_confirmed",
            ),
            models.UniqueConstraint(
                fields=["person"],
                condition=models.Q(
                    resolution_status="confirmed",
                    is_primary=True,
                ),
                name="uq_people_accounts_primary",
            ),
        ]


class AccountProfileSnapshot(models.Model):
    id = models.BigAutoField(primary_key=True)
    native_account_id = models.TextField(db_column="author_id", null=True, editable=False)
    account = models.ForeignKey(
        Account,
        on_delete=models.CASCADE,
        related_name="profile_snapshots",
        db_column="account_key",
        to_field="account_key",
    )
    profile_hash = models.CharField(max_length=64)
    first_observed_at = models.DateTimeField()
    last_observed_at = models.DateTimeField()
    observation_count = models.PositiveIntegerField(default=1)
    first_source_kind = models.CharField(max_length=32)
    first_source_post = models.ForeignKey(
        Post,
        on_delete=models.SET_NULL,
        related_name="profile_snapshots",
        blank=True,
        null=True,
    )
    first_source_run = models.TextField(blank=True, null=True)
    handle = models.CharField(max_length=64, blank=True, null=True)
    display_name = models.TextField(blank=True, null=True)
    description = models.TextField(blank=True, null=True)
    profile_bio_text = models.TextField(blank=True, null=True)
    geolocation = models.ForeignKey(
        Geolocation, on_delete=models.PROTECT,
        related_name="profile_snapshots", blank=True, null=True,
    )
    profile_image_url = models.URLField(max_length=2048, blank=True, null=True)
    verified = models.BooleanField(blank=True, null=True)
    is_blue_verified = models.BooleanField(blank=True, null=True)
    verified_type = models.ForeignKey(AccountVerificationType, blank=True, null=True, on_delete=models.PROTECT, related_name="+")
    affiliate_target_username = models.CharField(max_length=64, blank=True, null=True)
    affiliate_target_url = models.URLField(max_length=2048, blank=True, null=True)
    affiliate_label_description = models.TextField(blank=True, null=True)
    affiliate_badge_image_url = models.URLField(max_length=2048, blank=True, null=True)
    affiliate_label_type = models.ForeignKey(ProviderLabelType, blank=True, null=True, on_delete=models.PROTECT, related_name="+")
    affiliate_display_type = models.ForeignKey(ProviderLabelDisplayType, blank=True, null=True, on_delete=models.PROTECT, related_name="+")
    present_fields = models.JSONField(default=list)
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "account_profile_snapshots"
        ordering = ["account_id", "first_observed_at", "id"]
        indexes = [
            models.Index(
                fields=["account", "-last_observed_at"],
                name="idx_profile_snap_account_last",
            ),
            models.Index(
                fields=["last_observed_at", "id"],
                name="idx_profile_snap_obs_id",
            ),
            models.Index(fields=["profile_hash"], name="idx_profile_snap_hash"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(last_observed_at__gte=models.F("first_observed_at")),
                name="ck_profile_snap_window",
            ),
            models.CheckConstraint(
                condition=models.Q(observation_count__gte=1),
                name="ck_profile_snap_count",
            ),
            models.UniqueConstraint(
                fields=["account", "profile_hash", "first_observed_at"],
                name="uq_profile_snap_identity",
            ),
        ]


class AccountProfileTextTranslation(models.Model):
    """A translated profile text tied to its account, source role and version."""

    class SourceTextRole(models.TextChoices):
        DESCRIPTION = "description", "Description"
        PROFILE_BIO_TEXT = "profile_bio_text", "Profile biography"
        LEGACY_UNKNOWN = "legacy_unknown", "Legacy role unknown"

    account = models.ForeignKey(
        Account,
        on_delete=models.CASCADE,
        related_name="profile_text_translations",
        db_column="account_key",
    )
    profile_snapshot = models.ForeignKey(
        AccountProfileSnapshot,
        on_delete=models.PROTECT,
        related_name="text_translations",
        null=True,
        blank=True,
    )
    source_text_role = models.CharField(max_length=24, choices=SourceTextRole.choices)
    source_text_sha256 = models.CharField(max_length=64, null=True, blank=True)
    locale = models.ForeignKey(
        Locale,
        on_delete=models.PROTECT,
        related_name="account_profile_translations",
    )
    text = models.TextField()
    definition_version = models.ForeignKey(
        DefinitionVersion,
        on_delete=models.PROTECT,
        related_name="account_profile_translations",
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "account_profile_text_translations"
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "account",
                    "profile_snapshot",
                    "source_text_role",
                    "source_text_sha256",
                    "locale",
                    "definition_version",
                ],
                nulls_distinct=False,
                name="uq_account_profile_text_translation",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    source_text_role__in=[
                        "description",
                        "profile_bio_text",
                        "legacy_unknown",
                    ]
                ),
                name="ck_account_profile_translation_role",
            ),
            models.CheckConstraint(
                condition=models.Q(source_text_sha256__isnull=True)
                | models.Q(source_text_sha256__regex=r"^[0-9a-f]{64}$"),
                name="ck_account_profile_translation_source_hash",
            ),
            models.CheckConstraint(
                condition=~models.Q(text=""),
                name="ck_account_profile_translation_nonempty",
            ),
        ]


class ProfileMovementCandidate(models.Model):
    STATUSES = (("pending", "Pending"), ("succeeded", "Succeeded"), ("failed", "Failed"))

    id = models.BigAutoField(primary_key=True)
    native_account_id = models.TextField(db_column="author_id", null=True, editable=False)
    account = models.ForeignKey(
        Account, on_delete=models.CASCADE, related_name="profile_movement_candidates",
        db_column="account_key", to_field="account_key",
    )
    prior_snapshot = models.ForeignKey(
        AccountProfileSnapshot, on_delete=models.PROTECT,
        related_name="movement_candidates_as_prior",
    )
    new_snapshot = models.ForeignKey(
        AccountProfileSnapshot, on_delete=models.PROTECT,
        related_name="movement_candidates_as_new",
    )
    source_post = models.ForeignKey(
        Post, on_delete=models.PROTECT, related_name="profile_movement_candidates",
    )
    prior_description = models.TextField()
    new_description = models.TextField()
    observed_at = models.DateTimeField()
    effective_date = models.CharField(max_length=10, blank=True, null=True)
    effective_date_precision = models.CharField(
        max_length=16, choices=DATE_PRECISION_CHOICES, default="unknown"
    )
    movement_identity = models.CharField(max_length=64, unique=True)
    status = models.CharField(max_length=16, choices=STATUSES, default="pending")
    attempts = models.PositiveSmallIntegerField(default=0)
    last_error_code = models.CharField(max_length=128, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "profile_movement_candidates"
        constraints = [
            models.UniqueConstraint(
                fields=["account", "prior_snapshot", "new_snapshot"],
                name="uq_profile_movement_transition",
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=["pending", "succeeded", "failed"]),
                name="ck_profile_movement_status",
            ),
            models.CheckConstraint(
                condition=_precision_value_condition(
                    "effective_date", "effective_date_precision"
                ),
                name="ck_profile_movement_date_precision",
            ),
        ]


class PersonBrandAffiliation(models.Model):
    AFFILIATION_TYPES = (
        ("employment", "Employment"),
        ("founder", "Founder"),
        ("advisor", "Advisor"),
        ("board_member", "Board member"),
        ("contractor", "Contractor"),
        ("ambassador", "Ambassador"),
        ("creator_partner", "Creator partner"),
        ("affiliate", "Affiliate"),
        ("investor", "Investor"),
        ("community", "Community"),
        ("other", "Other"),
    )

    id = models.BigAutoField(primary_key=True)
    person = models.ForeignKey(
        Person,
        on_delete=models.CASCADE,
        related_name="brand_affiliations",
    )
    brand = models.ForeignKey(
        Brand,
        on_delete=models.PROTECT,
        related_name="person_affiliations",
        to_field="nickname",
        blank=True,
        null=True,
    )
    brand_discovery_candidate = models.ForeignKey(
        "BrandDiscoveryCandidate",
        on_delete=models.PROTECT,
        related_name="person_affiliations",
        blank=True,
        null=True,
    )
    affiliation_type_reference = models.ForeignKey(
        AffiliationType,
        db_column="affiliation_type_id",
        on_delete=models.PROTECT,
        related_name="affiliations",
    )
    observed_organization_name = models.TextField()
    observed_organization_handle = models.CharField(
        max_length=64, blank=True, null=True
    )
    title_raw = models.TextField(blank=True, null=True)
    title_normalized = models.TextField(blank=True, null=True)
    department = models.TextField(blank=True, null=True)
    team = models.TextField(blank=True, null=True)
    job_function = models.TextField(blank=True, null=True)
    seniority = models.TextField(blank=True, null=True)
    employment_type = models.TextField(blank=True, null=True)
    status = models.CharField(
        max_length=16,
        choices=RELATIONSHIP_STATUS_CHOICES,
        default="unknown",
    )
    start_date = models.CharField(max_length=10, blank=True, null=True)
    start_date_precision = models.CharField(
        max_length=16,
        choices=DATE_PRECISION_CHOICES,
        default="unknown",
    )
    end_date = models.CharField(max_length=10, blank=True, null=True)
    end_date_precision = models.CharField(
        max_length=16,
        choices=DATE_PRECISION_CHOICES,
        default="unknown",
    )
    geolocation = models.ForeignKey(
        Geolocation, on_delete=models.PROTECT,
        related_name="person_affiliations", blank=True, null=True,
    )
    workplace_type = models.TextField(blank=True, null=True)
    description = models.TextField(blank=True, null=True)
    confidence = models.FloatField(blank=True, null=True)
    review_status = models.CharField(
        max_length=16,
        choices=REVIEW_STATUS_CHOICES,
        default="pending",
    )
    review_note = models.TextField(blank=True, default="")
    reviewed_at = models.DateTimeField(blank=True, null=True)
    source_system = models.CharField(max_length=64, blank=True, null=True)
    external_id = models.TextField(blank=True, null=True)
    claim_identity = models.CharField(max_length=64, unique=True)
    superseded_by = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True,
        related_name="replaced_claims",
    )
    superseded_at = models.DateTimeField(null=True, blank=True)
    superseded_by_reviewer = models.TextField(blank=True, default="")
    supersession_reason = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "people_brand_affiliations"
        ordering = ["person_id", "brand_id", "id"]
        indexes = [
            models.Index(
                fields=["brand", "affiliation_type_reference", "status"],
                name="idx_pba_brand_type_status",
            ),
            models.Index(
                fields=["person", "affiliation_type_reference"],
                name="idx_pba_person_type",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        brand__isnull=False,
                        brand_discovery_candidate__isnull=True,
                    )
                    | models.Q(
                        brand__isnull=True,
                        brand_discovery_candidate__isnull=False,
                    )
                ),
                name="ck_pba_one_organization",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    status__in=[value for value, _label in RELATIONSHIP_STATUS_CHOICES]
                ),
                name="ck_pba_status",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    review_status__in=[value for value, _label in REVIEW_STATUS_CHOICES]
                ),
                name="ck_pba_review_status",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(confidence__isnull=True)
                    | (models.Q(confidence__gte=0.0) & models.Q(confidence__lte=1.0))
                ),
                name="ck_pba_confidence",
            ),
            models.CheckConstraint(
                condition=_precision_value_condition(
                    "start_date", "start_date_precision"
                ),
                name="ck_pba_start_precision",
            ),
            models.CheckConstraint(
                condition=_precision_value_condition("end_date", "end_date_precision"),
                name="ck_pba_end_precision",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(start_date__isnull=True)
                    | models.Q(end_date__isnull=True)
                    | ~models.Q(start_date_precision=models.F("end_date_precision"))
                    | models.Q(start_date__lte=models.F("end_date"))
                ),
                name="ck_pba_comparable_dates",
            ),
        ]


class PersonBrandAffiliationEvidence(models.Model):
    id = models.BigAutoField(primary_key=True)
    affiliation = models.ForeignKey(
        PersonBrandAffiliation,
        on_delete=models.CASCADE,
        related_name="evidence",
    )
    source_post = models.ForeignKey(
        Post,
        on_delete=models.SET_NULL,
        related_name="affiliation_evidence",
        blank=True,
        null=True,
    )
    source_profile_snapshot = models.ForeignKey(
        AccountProfileSnapshot,
        on_delete=models.SET_NULL,
        related_name="affiliation_evidence",
        blank=True,
        null=True,
    )
    source_url = models.URLField(max_length=2048, blank=True, null=True)
    evidence_text = models.TextField(blank=True, default="")
    observed_at = models.DateTimeField()
    extraction_method = models.CharField(max_length=64)
    extraction_model = models.TextField(blank=True, null=True)
    extraction_prompt_version = models.TextField(blank=True, null=True)
    confidence = models.FloatField(blank=True, null=True)
    review_status = models.CharField(
        max_length=16,
        choices=REVIEW_STATUS_CHOICES,
        default="pending",
    )
    reviewer = models.TextField(blank=True, null=True)
    review_note = models.TextField(blank=True, default="")
    reviewed_at = models.DateTimeField(blank=True, null=True)
    evidence_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "people_brand_affiliation_evidence"
        ordering = ["affiliation_id", "observed_at", "id"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    review_status__in=[value for value, _label in REVIEW_STATUS_CHOICES]
                ),
                name="ck_pbae_review_status",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(source_post__isnull=False)
                    | models.Q(source_profile_snapshot__isnull=False)
                    | (models.Q(source_url__isnull=False) & ~models.Q(source_url=""))
                ),
                name="ck_pbae_has_source",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(confidence__isnull=True)
                    | (models.Q(confidence__gte=0.0) & models.Q(confidence__lte=1.0))
                ),
                name="ck_pbae_confidence",
            ),
            models.UniqueConstraint(
                fields=["affiliation", "evidence_hash"],
                name="uq_pbae_affiliation_hash",
            ),
        ]


class BrandDiscoveryCandidate(models.Model):
    id = models.BigAutoField(primary_key=True)
    observed_name = models.TextField()
    aliases = models.JSONField(default=list)
    candidate_handles = models.JSONField(default=list)
    organization_ai_relationship = models.TextField(blank=True, null=True)
    source_post = models.ForeignKey(
        Post,
        on_delete=models.SET_NULL,
        related_name="brand_discovery_candidates",
        blank=True,
        null=True,
    )
    source_query = models.ForeignKey(
        SearchQuery,
        on_delete=models.SET_NULL,
        related_name="brand_discovery_candidates",
        blank=True,
        null=True,
    )
    source_identities = models.JSONField(default=list)
    confidence = models.FloatField(blank=True, null=True)
    verification_status = models.CharField(
        max_length=16,
        choices=REVIEW_STATUS_CHOICES,
        default="pending",
    )
    reviewer = models.TextField(blank=True, null=True)
    review_note = models.TextField(blank=True, default="")
    reviewed_at = models.DateTimeField(blank=True, null=True)
    reviewed_brand = models.ForeignKey(
        Brand,
        on_delete=models.PROTECT,
        related_name="discovery_candidates",
        blank=True,
        null=True,
        to_field="nickname",
    )
    candidate_identity = models.CharField(max_length=64, unique=True)
    first_observed_at = models.DateTimeField()
    last_observed_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "brand_discovery_candidates"
        ordering = ["observed_name", "id"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    verification_status__in=[
                        value for value, _label in REVIEW_STATUS_CHOICES
                    ]
                ),
                name="ck_brand_candidate_review",
            ),
            models.CheckConstraint(
                condition=models.Q(last_observed_at__gte=models.F("first_observed_at")),
                name="ck_brand_candidate_window",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(confidence__isnull=True)
                    | (models.Q(confidence__gte=0.0) & models.Q(confidence__lte=1.0))
                ),
                name="ck_brand_candidate_conf",
            ),
        ]


class BrandDiscoveryCandidateToken(models.Model):
    """One exact, reviewable spelling observed for an unresolved organization."""

    TOKEN_KINDS = (
        ("spelling", "Spelling"),
        ("handle", "Handle"),
        ("nickname", "Nickname"),
    )

    id = models.BigAutoField(primary_key=True)
    candidate = models.ForeignKey(
        BrandDiscoveryCandidate,
        on_delete=models.CASCADE,
        related_name="exact_tokens",
    )
    form = models.TextField()
    kind = models.CharField(max_length=16, choices=TOKEN_KINDS)
    script = models.CharField(max_length=16)
    first_observed_at = models.DateTimeField()
    last_observed_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "brand_discovery_candidate_tokens"
        ordering = ["candidate_id", "kind", "form", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["candidate", "form", "kind"],
                name="uq_brand_candidate_token_exact",
            ),
            models.CheckConstraint(
                condition=~models.Q(form=""), name="ck_brand_candidate_token_form"
            ),
            models.CheckConstraint(
                condition=models.Q(kind__in=["spelling", "handle", "nickname"]),
                name="ck_brand_candidate_token_kind",
            ),
            models.CheckConstraint(
                condition=models.Q(last_observed_at__gte=models.F("first_observed_at")),
                name="ck_brand_candidate_token_window",
            ),
        ]


class BrandDiscoveryCandidateTokenEvidence(models.Model):
    """Source-bound observation of an exact candidate token."""

    RARE_TYPES = (
        ("personnel_changes", "Personnel changes"),
        ("job_listings", "Job listings"),
        ("events", "Events"),
        ("opportunities", "Opportunities"),
        ("model_releases", "Model releases"),
    )

    id = models.BigAutoField(primary_key=True)
    token = models.ForeignKey(
        BrandDiscoveryCandidateToken,
        on_delete=models.CASCADE,
        related_name="evidence",
    )
    source_hit = models.ForeignKey(
        "RareTypeSearchHit",
        on_delete=models.PROTECT,
        related_name="candidate_token_evidence",
        blank=True,
        null=True,
    )
    source_profile_movement = models.ForeignKey(
        ProfileMovementCandidate,
        on_delete=models.PROTECT,
        related_name="candidate_token_evidence",
        blank=True,
        null=True,
    )
    source_post = models.ForeignKey(
        Post,
        on_delete=models.PROTECT,
        related_name="candidate_token_evidence",
        db_column="source_post_id",
        to_field="tweet_id",
    )
    rare_type = models.CharField(max_length=32, choices=RARE_TYPES)
    observed_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "brand_discovery_candidate_token_evidence"
        ordering = ["token_id", "observed_at", "source_post_id", "rare_type", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["token", "source_hit", "source_post", "rare_type"],
                condition=models.Q(source_hit__isnull=False),
                name="uq_candidate_token_hit_evidence",
            ),
            models.UniqueConstraint(
                fields=["token", "source_profile_movement", "source_post", "rare_type"],
                condition=models.Q(source_profile_movement__isnull=False),
                name="uq_candidate_token_movement_evidence",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(source_hit__isnull=False, source_profile_movement__isnull=True)
                    | models.Q(source_hit__isnull=True, source_profile_movement__isnull=False)
                ),
                name="ck_candidate_token_one_source",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    rare_type__in=[
                        "personnel_changes",
                        "job_listings",
                        "events",
                        "opportunities",
                        "model_releases",
                    ]
                ),
                name="ck_brand_candidate_token_rare_type",
            ),
        ]


class JobListing(models.Model):
    APPLICATION_ROUTE_KINDS = (
        ("direct_url", "Direct URL"),
        ("careers_page", "Careers page"),
        ("email", "Email"),
        ("qr", "QR"),
        ("direct_message", "Direct message"),
        ("other", "Other"),
        ("unresolved", "Unresolved"),
    )
    LISTING_STATUSES = (
        ("open", "Open"),
        ("closed", "Closed"),
        ("future", "Future"),
        ("unknown", "Unknown"),
    )

    id = models.BigAutoField(primary_key=True)
    brand = models.ForeignKey(
        Brand,
        on_delete=models.PROTECT,
        related_name="job_listings",
        blank=True,
        null=True,
        to_field="nickname",
    )
    brand_discovery_candidate = models.ForeignKey(
        BrandDiscoveryCandidate,
        on_delete=models.PROTECT,
        related_name="job_listings",
        blank=True,
        null=True,
    )
    hiring_organization = models.TextField()
    # Null means the listing was extracted from an X post. A non-null key
    # makes the official-site reconciler the authority for this row.
    source_key = models.CharField(max_length=64, blank=True, null=True, db_index=True)
    source_name = models.TextField(blank=True, null=True)
    source_listing_id = models.TextField(blank=True, null=True)
    canonical_url = models.URLField(max_length=2048, blank=True, null=True)
    application_url = models.URLField(max_length=2048, blank=True, null=True)
    application_route_kind = models.CharField(
        max_length=32,
        choices=APPLICATION_ROUTE_KINDS,
        default="unresolved",
    )
    application_contact = models.TextField(blank=True, null=True)
    application_resolution_status = models.CharField(
        max_length=32, blank=True, null=True
    )
    title = models.TextField()
    description_html = models.TextField(blank=True, null=True)
    description_text = models.TextField(blank=True, null=True)
    department = models.TextField(blank=True, null=True)
    team = models.TextField(blank=True, null=True)
    geolocation_source_archive = models.ForeignKey(
        "CollectionEvidenceArchive", on_delete=models.PROTECT,
        related_name="current_job_location_sources", blank=True, null=True,
    )
    remote_applicant_restrictions = models.TextField(blank=True, null=True)
    salary_text = models.TextField(blank=True, null=True)
    salary_min = models.DecimalField(
        max_digits=18, decimal_places=2, blank=True, null=True
    )
    salary_max = models.DecimalField(
        max_digits=18, decimal_places=2, blank=True, null=True
    )
    salary_currency_reference = models.ForeignKey(
        Currency, on_delete=models.PROTECT, db_column="salary_currency_id",
        related_name="job_listings", blank=True, null=True,
    )
    salary_period_reference = models.ForeignKey(
        SalaryPeriod, on_delete=models.PROTECT, db_column="salary_period_id",
        related_name="job_listings", blank=True, null=True,
    )
    posted_at = models.DateTimeField(blank=True, null=True)
    updated_source_at = models.DateTimeField(blank=True, null=True)
    first_seen_at = models.DateTimeField()
    last_seen_at = models.DateTimeField()
    expires_at = models.DateTimeField(blank=True, null=True)
    closed_at = models.DateTimeField(blank=True, null=True)
    status = models.CharField(
        max_length=16,
        choices=LISTING_STATUSES,
        default="unknown",
    )
    consecutive_missing_snapshots = models.PositiveSmallIntegerField(default=0)
    last_complete_source_sync_at = models.DateTimeField(blank=True, null=True)
    campaign_openings = models.PositiveIntegerField(blank=True, null=True)
    role_openings = models.PositiveIntegerField(blank=True, null=True)
    skills = models.JSONField(default=list)
    responsibilities = models.JSONField(default=list)
    qualifications = models.JSONField(default=list)
    education_requirements = models.TextField(blank=True, null=True)
    experience_requirements = models.TextField(blank=True, null=True)
    benefits = models.JSONField(default=list)
    eligibility = models.TextField(blank=True, null=True)
    source_language = models.CharField(max_length=32, blank=True, null=True)
    listing_identity = models.CharField(max_length=64, unique=True)
    content_hash = models.CharField(max_length=64, blank=True, null=True)
    extraction_version = models.TextField(blank=True, null=True)
    extraction_confidence = models.FloatField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "job_listings"
        ordering = ["-first_seen_at", "id"]
        indexes = [
            models.Index(fields=["brand", "status"], name="idx_jobs_brand_status"),
            models.Index(
                fields=["source_key", "status"], name="idx_jobs_source_status"
            ),
            models.Index(
                fields=["status", "expires_at"], name="idx_jobs_status_expiry"
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        brand__isnull=False,
                        brand_discovery_candidate__isnull=True,
                    )
                    | models.Q(
                        brand__isnull=True,
                        brand_discovery_candidate__isnull=False,
                    )
                ),
                name="ck_jobs_one_organization",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    application_route_kind__in=[
                        "direct_url",
                        "careers_page",
                        "email",
                        "qr",
                        "direct_message",
                        "other",
                        "unresolved",
                    ]
                ),
                name="ck_jobs_application_route",
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=["open", "closed", "future", "unknown"]),
                name="ck_jobs_status",
            ),
            models.CheckConstraint(
                condition=models.Q(last_seen_at__gte=models.F("first_seen_at")),
                name="ck_jobs_seen_window",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(salary_min__isnull=True)
                    | models.Q(salary_max__isnull=True)
                    | models.Q(salary_max__gte=models.F("salary_min"))
                ),
                name="ck_jobs_salary_range",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(salary_min__isnull=True)
                    | models.Q(salary_min__gte=0)
                )
                & (
                    models.Q(salary_max__isnull=True)
                    | models.Q(salary_max__gte=0)
                ),
                name="ck_jobs_salary_nonnegative",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(campaign_openings__isnull=True)
                    | models.Q(campaign_openings__gte=1)
                ),
                name="ck_jobs_campaign_openings",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(role_openings__isnull=True)
                    | models.Q(role_openings__gte=1)
                ),
                name="ck_jobs_role_openings",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(extraction_confidence__isnull=True)
                    | (
                        models.Q(extraction_confidence__gte=0.0)
                        & models.Q(extraction_confidence__lte=1.0)
                    )
                ),
                name="ck_jobs_extraction_conf",
            ),
        ]


class JobListingLocation(models.Model):
    """An ordered location occurrence pinned to immutable source evidence.

    Repeated wording remains separate evidence. Readers use the resolved place;
    reported_value is a correction input, never a canonical display fallback.
    """

    listing = models.ForeignKey(JobListing, on_delete=models.PROTECT, related_name="location_occurrences")
    geolocation = models.ForeignKey(
        Geolocation, on_delete=models.PROTECT, related_name="job_occurrences", blank=True, null=True,
    )
    evidence = models.ForeignKey(
        "JobListingEvidence", on_delete=models.PROTECT, related_name="location_occurrences", blank=True, null=True,
    )
    source_archive = models.ForeignKey(
        "CollectionEvidenceArchive", on_delete=models.PROTECT, related_name="job_location_occurrences",
    )
    ordinal = models.PositiveIntegerField()
    observed_at = models.DateTimeField(blank=True, null=True)
    recorded_at = models.DateTimeField(default=timezone.now)
    superseded_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        db_table = "job_listing_locations"
        ordering = ["listing_id", "ordinal", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["listing", "ordinal"], condition=models.Q(superseded_at__isnull=True),
                name="uq_job_location_current_ordinal",
            ),
            models.UniqueConstraint(
                fields=["listing", "source_archive", "ordinal", "observed_at"],
                condition=models.Q(observed_at__isnull=False),
                name="uq_job_location_source_occurrence",
            ),
            models.UniqueConstraint(
                fields=["listing", "source_archive", "ordinal", "recorded_at"],
                condition=models.Q(observed_at__isnull=True),
                name="uq_job_location_recorded_occurrence",
            ),
            models.CheckConstraint(
                condition=models.Q(superseded_at__isnull=True) | models.Q(superseded_at__gte=models.F("recorded_at")),
                name="ck_job_location_recorded_window",
            ),
        ]


class JobSourceSyncRun(models.Model):
    RUN_STATUSES = (
        ("running", "Running"),
        ("succeeded", "Succeeded"),
        ("partial", "Partial"),
        ("failed", "Failed"),
        ("skipped", "Skipped"),
    )

    id = models.BigAutoField(primary_key=True)
    source_key = models.CharField(max_length=64)
    status = models.CharField(max_length=16, choices=RUN_STATUSES, default="running")
    started_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(blank=True, null=True)
    snapshot_complete = models.BooleanField(default=False)
    declared_total = models.PositiveIntegerField(blank=True, null=True)
    observed_total = models.PositiveIntegerField(blank=True, null=True)
    created_count = models.PositiveIntegerField(default=0)
    updated_count = models.PositiveIntegerField(default=0)
    unchanged_count = models.PositiveIntegerField(default=0)
    reopened_count = models.PositiveIntegerField(default=0)
    closed_count = models.PositiveIntegerField(default=0)
    error_summary = models.TextField(blank=True, default="")
    metadata = models.JSONField(default=dict)

    class Meta:
        db_table = "job_source_sync_runs"
        ordering = ["-started_at", "id"]
        indexes = [
            models.Index(
                fields=["source_key", "started_at"],
                name="idx_job_sync_source_started",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    status__in=["running", "succeeded", "partial", "failed", "skipped"]
                ),
                name="ck_job_sync_run_status",
            ),
        ]


class JobSourceState(models.Model):
    source_key = models.CharField(max_length=64, primary_key=True)
    lease_token = models.CharField(max_length=64, blank=True, null=True)
    lease_expires_at = models.DateTimeField(blank=True, null=True)
    active_run = models.ForeignKey(
        JobSourceSyncRun,
        on_delete=models.SET_NULL,
        related_name="active_source_states",
        blank=True,
        null=True,
    )
    last_successful_at = models.DateTimeField(blank=True, null=True)
    last_snapshot_count = models.PositiveIntegerField(blank=True, null=True)
    last_error = models.TextField(blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "job_source_states"
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(lease_token__isnull=True, lease_expires_at__isnull=True)
                    | models.Q(
                        lease_token__isnull=False, lease_expires_at__isnull=False
                    )
                ),
                name="ck_job_source_lease_complete",
            )
        ]

    def lease_is_active(self, *, now=None) -> bool:
        current = now or timezone.now()
        return bool(
            self.lease_token
            and self.lease_expires_at
            and self.lease_expires_at > current
        )


class JobListingEvidence(models.Model):
    SOURCE_RELATIONSHIPS = (
        ("official", "Official"),
        ("staff", "Staff"),
        ("third_party", "Third party"),
    )
    EXTRACTION_METHODS = (
        ("structured_text", "Structured text"),
        ("ocr", "OCR"),
        ("vision", "Vision"),
        ("manual", "Manual"),
    )

    id = models.BigAutoField(primary_key=True)
    listing = models.ForeignKey(
        JobListing,
        on_delete=models.CASCADE,
        related_name="evidence",
    )
    source_post = models.ForeignKey(
        Post,
        on_delete=models.SET_NULL,
        related_name="job_listing_evidence",
        blank=True,
        null=True,
    )
    source_url = models.URLField(max_length=2048, blank=True, null=True)
    observed_author_handle = models.CharField(max_length=64, blank=True, null=True)
    observed_author_display_name = models.TextField(blank=True, null=True)
    source_relationship = models.CharField(max_length=16, choices=SOURCE_RELATIONSHIPS)
    evidence_text = models.TextField(blank=True, default="")
    linked_urls = models.JSONField(default=list)
    observed_at = models.DateTimeField()
    media_url = models.URLField(max_length=2048, blank=True, null=True)
    media_hash = models.CharField(max_length=64, blank=True, null=True)
    extraction_method = models.CharField(max_length=32, choices=EXTRACTION_METHODS)
    image_derived_fields = models.JSONField(default=list)
    confidence = models.FloatField(blank=True, null=True)
    extraction_identity = models.CharField(max_length=64)
    evidence_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "job_listing_evidence"
        ordering = ["listing_id", "observed_at", "id"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    source_relationship__in=[
                        "official",
                        "staff",
                        "third_party",
                    ]
                ),
                name="ck_job_evidence_relationship",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    extraction_method__in=[
                        "structured_text",
                        "ocr",
                        "vision",
                        "manual",
                    ]
                ),
                name="ck_job_evidence_method",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(source_post__isnull=False)
                    | (models.Q(source_url__isnull=False) & ~models.Q(source_url=""))
                    | (models.Q(media_url__isnull=False) & ~models.Q(media_url=""))
                ),
                name="ck_job_evidence_has_source",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(confidence__isnull=True)
                    | (models.Q(confidence__gte=0.0) & models.Q(confidence__lte=1.0))
                ),
                name="ck_job_evidence_conf",
            ),
            models.UniqueConstraint(
                fields=["listing", "evidence_hash"],
                name="uq_job_evidence_hash",
            ),
            # Target for the assignment tables' database-level same-job FKs.
            models.UniqueConstraint(
                fields=["id", "listing"], name="uq_job_evidence_owner",
            ),
        ]


class JobAssignmentResolution(models.TextChoices):
    RESOLVED = "resolved", "Resolved"
    UNRESOLVED = "unresolved", "Unresolved"


class JobClassificationAssignment(models.Model):
    """A current, source-supported assignment in one typed job dimension."""

    id = models.BigAutoField(primary_key=True)
    evidence = models.ForeignKey(
        JobListingEvidence, on_delete=models.RESTRICT, null=True, blank=True,
        related_name="+", db_constraint=False,
    )
    reported_value = models.TextField(null=True, blank=True)
    source_value_sha256 = models.CharField(max_length=64)
    normalizer_version = models.ForeignKey(
        DefinitionVersion, on_delete=models.PROTECT, null=True, blank=True,
        related_name="+",
    )
    resolution_state = models.CharField(
        max_length=16, choices=JobAssignmentResolution.choices,
    )

    class Meta:
        abstract = True
        constraints: ClassVar[list] = [
            models.UniqueConstraint(
                fields=["job_listing", "evidence", "source_value_sha256", "normalizer_version"],
                name="uq_%(class)s_source", nulls_distinct=False,
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(resolution_state="resolved", category__isnull=False)
                    | (models.Q(resolution_state="unresolved", category__isnull=True,
                                reported_value__isnull=False)
                       & ~models.Q(reported_value__regex=r"^[[:space:]]*$"))
                ),
                name="ck_%(class)s_resolution",
            ),
            models.CheckConstraint(
                condition=models.Q(source_value_sha256__regex=r"^[0-9a-f]{64}$"),
                name="ck_%(class)s_hash",
            ),
        ]


class JobFunctionAssignment(JobClassificationAssignment):
    job_listing = models.ForeignKey(JobListing, on_delete=models.CASCADE, related_name="function_assignments")
    category = models.ForeignKey(JobFunction, on_delete=models.PROTECT, null=True, blank=True)

    class Meta(JobClassificationAssignment.Meta):
        db_table = "job_function_assignments"


class JobSeniorityAssignment(JobClassificationAssignment):
    job_listing = models.ForeignKey(JobListing, on_delete=models.CASCADE, related_name="seniority_assignments")
    category = models.ForeignKey(SeniorityLevel, on_delete=models.PROTECT, null=True, blank=True)

    class Meta(JobClassificationAssignment.Meta):
        db_table = "job_seniority_assignments"


class JobEmploymentTypeAssignment(JobClassificationAssignment):
    job_listing = models.ForeignKey(JobListing, on_delete=models.CASCADE, related_name="employment_assignments")
    category = models.ForeignKey(EmploymentType, on_delete=models.PROTECT, null=True, blank=True)

    class Meta(JobClassificationAssignment.Meta):
        db_table = "job_employment_type_assignments"


class JobWorkplaceTypeAssignment(JobClassificationAssignment):
    job_listing = models.ForeignKey(JobListing, on_delete=models.CASCADE, related_name="workplace_assignments")
    category = models.ForeignKey(WorkplaceType, on_delete=models.PROTECT, null=True, blank=True)

    class Meta(JobClassificationAssignment.Meta):
        db_table = "job_workplace_type_assignments"


class JobOrganizationAIRelationshipAssignment(JobClassificationAssignment):
    job_listing = models.ForeignKey(JobListing, on_delete=models.CASCADE, related_name="organization_ai_assignments")
    category = models.ForeignKey(OrganizationAIRelationshipType, on_delete=models.PROTECT, null=True, blank=True)

    class Meta(JobClassificationAssignment.Meta):
        db_table = "job_organization_ai_relationship_assignments"


class JobRoleAIRelationshipAssignment(JobClassificationAssignment):
    job_listing = models.ForeignKey(JobListing, on_delete=models.CASCADE, related_name="role_ai_assignments")
    category = models.ForeignKey(RoleAIRelationshipType, on_delete=models.PROTECT, null=True, blank=True)

    class Meta(JobClassificationAssignment.Meta):
        db_table = "job_role_ai_relationship_assignments"


class DiscoveryRunBase(models.Model):
    RUN_STATUSES = (
        ("planned", "Planned"),
        ("running", "Running"),
        ("completed", "Completed"),
        ("failed", "Failed"),
        ("truncated", "Truncated"),
        ("blocked", "Blocked"),
    )

    run_identity = models.CharField(max_length=64, unique=True)
    run_id = models.TextField()
    cycle_id = models.TextField(blank=True, null=True)
    query = models.ForeignKey(SearchQuery, on_delete=models.PROTECT, related_name="+")
    query_text = models.TextField()
    query_hash = models.CharField(max_length=64)
    query_pack_version = models.TextField()
    provider_boundary = models.TextField()
    tool_boundary = models.TextField(blank=True, null=True)
    language = models.CharField(max_length=16)
    query_family = models.CharField(max_length=32)
    window_start = models.DateTimeField()
    window_end = models.DateTimeField()
    input_cursor = models.TextField(blank=True, null=True)
    output_cursor = models.TextField(blank=True, null=True)
    reviewed_post_count = models.PositiveIntegerField(default=0)
    accepted_post_count = models.PositiveIntegerField(default=0)
    excluded_count = models.PositiveIntegerField(default=0)
    exclusion_reasons = models.JSONField(default=dict)
    discovered_organization_count = models.PositiveIntegerField(default=0)
    provider_capabilities = models.JSONField(default=dict)
    provider_call_count = models.PositiveIntegerField(default=0)
    provider_credit_count = models.PositiveIntegerField(default=0)
    telemetry = models.JSONField(default=dict)
    limitations = models.JSONField(default=list)
    status = models.CharField(
        max_length=16,
        choices=RUN_STATUSES,
        default="planned",
    )
    started_at = models.DateTimeField(blank=True, null=True)
    completed_at = models.DateTimeField(blank=True, null=True)
    completion_reason = models.TextField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class JobDiscoveryRun(DiscoveryRunBase):
    extracted_listing_count = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "job_discovery_runs"
        ordering = ["-window_start", "id"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    status__in=[
                        value for value, _label in DiscoveryRunBase.RUN_STATUSES
                    ]
                ),
                name="ck_job_runs_status",
            ),
            models.CheckConstraint(
                condition=models.Q(window_end__gt=models.F("window_start")),
                name="ck_job_runs_window",
            ),
        ]


class PersonnelDiscoveryRun(DiscoveryRunBase):
    extracted_affiliation_count = models.PositiveIntegerField(default=0)
    extracted_evidence_count = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "personnel_discovery_runs"
        ordering = ["-window_start", "id"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    status__in=[
                        value for value, _label in DiscoveryRunBase.RUN_STATUSES
                    ]
                ),
                name="ck_personnel_runs_status",
            ),
            models.CheckConstraint(
                condition=models.Q(window_end__gt=models.F("window_start")),
                name="ck_personnel_runs_window",
            ),
        ]


class Event(models.Model):
    ATTENDANCE_MODES = (
        ("in_person", "In person"),
        ("online_live", "Online live"),
        ("hybrid", "Hybrid"),
        ("unknown", "Unknown"),
    )
    SOURCE_STATUSES = (
        ("scheduled", "Scheduled"),
        ("live", "Live"),
        ("completed", "Completed"),
        ("cancelled", "Cancelled"),
        ("postponed", "Postponed"),
        ("unknown", "Unknown"),
    )

    id = models.BigAutoField(primary_key=True)
    brand = models.ForeignKey(
        Brand,
        on_delete=models.PROTECT,
        related_name="events",
        blank=True,
        null=True,
        to_field="nickname",
    )
    brand_discovery_candidate = models.ForeignKey(
        BrandDiscoveryCandidate,
        on_delete=models.PROTECT,
        related_name="events",
        blank=True,
        null=True,
    )
    source_post = models.ForeignKey(
        Post,
        on_delete=models.PROTECT,
        related_name="extracted_events",
        blank=True,
        null=True,
    )
    source_url = models.URLField(max_length=2048, blank=True, null=True)
    canonical_url = models.URLField(max_length=2048, blank=True, null=True)
    external_event_source = models.TextField(blank=True, null=True)
    external_event_id = models.TextField(blank=True, null=True)
    normalized_title = models.TextField(blank=True, null=True)
    title = models.TextField()
    organizer_name = models.TextField()
    organizer_handle = models.CharField(max_length=64, blank=True, null=True)
    attendance_mode = models.CharField(
        max_length=16,
        choices=ATTENDANCE_MODES,
        default="unknown",
    )
    physical_location = models.TextField(blank=True, null=True)
    virtual_location = models.TextField(blank=True, null=True)
    attendance_url = models.URLField(max_length=2048, blank=True, null=True)
    start_value = models.CharField(max_length=64, blank=True, null=True)
    start_precision = models.CharField(
        max_length=16,
        choices=TEMPORAL_PRECISION_CHOICES,
        default="unknown",
    )
    end_value = models.CharField(max_length=64, blank=True, null=True)
    end_precision = models.CharField(
        max_length=16,
        choices=TEMPORAL_PRECISION_CHOICES,
        default="unknown",
    )
    source_timezone_reference = models.ForeignKey(
        TimeZone, db_column="source_timezone_id", null=True, on_delete=models.PROTECT
    )
    source_schedule_text = models.TextField(blank=True, null=True)
    source_status = models.CharField(
        max_length=16,
        choices=SOURCE_STATUSES,
        default="unknown",
    )
    first_seen_at = models.DateTimeField()
    last_seen_at = models.DateTimeField()
    event_identity = models.CharField(max_length=64, unique=True)
    content_hash = models.CharField(max_length=64, blank=True, null=True)
    extraction_version = models.TextField(blank=True, null=True)
    extraction_confidence = models.FloatField(blank=True, null=True)
    review_status = models.CharField(
        max_length=16,
        choices=REVIEW_STATUS_CHOICES,
        default="pending",
    )
    raw_payload = models.JSONField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "events"
        ordering = ["-first_seen_at", "id"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(brand__isnull=False, brand_discovery_candidate__isnull=True)
                    | models.Q(brand__isnull=True, brand_discovery_candidate__isnull=False)
                ),
                name="ck_events_one_organization",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    attendance_mode__in=[
                        "in_person",
                        "online_live",
                        "hybrid",
                        "unknown",
                    ]
                ),
                name="ck_events_attendance_mode",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    source_status__in=[
                        "scheduled",
                        "live",
                        "completed",
                        "cancelled",
                        "postponed",
                        "unknown",
                    ]
                ),
                name="ck_events_source_status",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    review_status__in=[value for value, _label in REVIEW_STATUS_CHOICES]
                ),
                name="ck_events_review_status",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(source_post__isnull=False)
                    | (models.Q(source_url__isnull=False) & ~models.Q(source_url=""))
                ),
                name="ck_events_has_source",
            ),
            models.CheckConstraint(
                condition=models.Q(last_seen_at__gte=models.F("first_seen_at")),
                name="ck_events_seen_window",
            ),
            models.CheckConstraint(
                condition=_precision_value_condition(
                    "start_value", "start_precision", allow_datetime=True
                ),
                name="ck_events_start_precision",
            ),
            models.CheckConstraint(
                condition=_precision_value_condition(
                    "end_value", "end_precision", allow_datetime=True
                ),
                name="ck_events_end_precision",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(extraction_confidence__isnull=True)
                    | (
                        models.Q(extraction_confidence__gte=0.0)
                        & models.Q(extraction_confidence__lte=1.0)
                    )
                ),
                name="ck_events_extraction_conf",
            ),
        ]


class EventEvidence(models.Model):
    """One source observation supporting a canonical event occurrence."""

    id = models.BigAutoField(primary_key=True)
    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="evidence")
    source_post = models.ForeignKey(
        Post,
        on_delete=models.PROTECT,
        related_name="event_evidence",
        blank=True,
        null=True,
    )
    source_url = models.URLField(max_length=2048, blank=True, null=True)
    observed_title = models.TextField()
    observed_organizer_name = models.TextField(blank=True, default="")
    observed_start_value = models.CharField(max_length=64, blank=True, null=True)
    observed_start_precision = models.CharField(
        max_length=16,
        choices=TEMPORAL_PRECISION_CHOICES,
        default="unknown",
    )
    observed_end_value = models.CharField(max_length=64, blank=True, null=True)
    observed_end_precision = models.CharField(
        max_length=16,
        choices=TEMPORAL_PRECISION_CHOICES,
        default="unknown",
    )
    observed_at = models.DateTimeField()
    extraction_version = models.TextField(blank=True, null=True)
    extraction_confidence = models.FloatField(blank=True, null=True)
    raw_payload = models.JSONField(blank=True, null=True)
    evidence_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "event_evidence"
        ordering = ["event_id", "observed_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["event", "source_post", "evidence_hash"],
                name="uq_event_evidence_observation",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(source_post__isnull=False)
                    | (models.Q(source_url__isnull=False) & ~models.Q(source_url=""))
                ),
                name="ck_event_evidence_has_source",
            ),
            models.CheckConstraint(
                condition=_precision_value_condition(
                    "observed_start_value",
                    "observed_start_precision",
                    allow_datetime=True,
                ),
                name="ck_event_evidence_start_precision",
            ),
            models.CheckConstraint(
                condition=_precision_value_condition(
                    "observed_end_value",
                    "observed_end_precision",
                    allow_datetime=True,
                ),
                name="ck_event_evidence_end_precision",
            ),
        ]


class Opportunity(models.Model):
    OPPORTUNITY_TYPES = (
        ("giveaway", "Giveaway"),
        ("discount", "Discount"),
        ("free_credits", "Free credits"),
        ("beta_access", "Beta access"),
        ("grant", "Grant"),
        ("bounty", "Bounty"),
        ("contest", "Contest"),
        ("referral", "Referral"),
        ("collaboration", "Collaboration"),
        ("other", "Other"),
    )
    SOURCE_STATUSES = (
        ("upcoming", "Upcoming"),
        ("open", "Open"),
        ("closed", "Closed"),
        ("cancelled", "Cancelled"),
        ("unknown", "Unknown"),
    )

    id = models.BigAutoField(primary_key=True)
    brand = models.ForeignKey(
        Brand,
        on_delete=models.PROTECT,
        related_name="opportunities",
        blank=True,
        null=True,
        to_field="nickname",
    )
    brand_discovery_candidate = models.ForeignKey(
        BrandDiscoveryCandidate,
        on_delete=models.PROTECT,
        related_name="opportunities",
        blank=True,
        null=True,
    )
    related_event = models.ForeignKey(
        Event,
        on_delete=models.SET_NULL,
        related_name="opportunities",
        blank=True,
        null=True,
    )
    source_post = models.ForeignKey(
        Post,
        on_delete=models.SET_NULL,
        related_name="extracted_opportunities",
        blank=True,
        null=True,
    )
    source_url = models.URLField(max_length=2048, blank=True, null=True)
    sponsor_name = models.TextField()
    sponsor_handle = models.CharField(max_length=64, blank=True, null=True)
    opportunity_type_reference = models.ForeignKey(
        OpportunityType,
        db_column="opportunity_type_id",
        on_delete=models.PROTECT,
        related_name="opportunities",
    )
    action_type = models.TextField()
    action_url = models.URLField(max_length=2048, blank=True, null=True)
    benefit_type = models.TextField()
    benefit_value = models.DecimalField(
        max_digits=18, decimal_places=2, blank=True, null=True
    )
    benefit_currency = models.CharField(max_length=8, blank=True, null=True)
    benefit_text = models.TextField(blank=True, null=True)
    eligibility = models.TextField(blank=True, null=True)
    geographic_restrictions = models.TextField(blank=True, null=True)
    open_value = models.CharField(max_length=64, blank=True, null=True)
    open_precision = models.CharField(
        max_length=16,
        choices=TEMPORAL_PRECISION_CHOICES,
        default="unknown",
    )
    close_value = models.CharField(max_length=64, blank=True, null=True)
    close_precision = models.CharField(
        max_length=16,
        choices=TEMPORAL_PRECISION_CHOICES,
        default="unknown",
    )
    source_timezone_reference = models.ForeignKey(
        TimeZone, db_column="source_timezone_id", null=True, on_delete=models.PROTECT
    )
    source_availability_text = models.TextField(blank=True, null=True)
    source_status = models.CharField(
        max_length=16,
        choices=SOURCE_STATUSES,
        default="unknown",
    )
    first_seen_at = models.DateTimeField()
    last_seen_at = models.DateTimeField()
    opportunity_identity = models.CharField(max_length=64, unique=True)
    content_hash = models.CharField(max_length=64, blank=True, null=True)
    extraction_version = models.TextField(blank=True, null=True)
    extraction_confidence = models.FloatField(blank=True, null=True)
    review_status = models.CharField(
        max_length=16,
        choices=REVIEW_STATUS_CHOICES,
        default="pending",
    )
    raw_payload = models.JSONField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "opportunities"
        ordering = ["-first_seen_at", "id"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(brand__isnull=False, brand_discovery_candidate__isnull=True)
                    | models.Q(brand__isnull=True, brand_discovery_candidate__isnull=False)
                ),
                name="ck_opportunities_one_organization",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    source_status__in=[
                        "upcoming",
                        "open",
                        "closed",
                        "cancelled",
                        "unknown",
                    ]
                ),
                name="ck_opportunities_source_status",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    review_status__in=[value for value, _label in REVIEW_STATUS_CHOICES]
                ),
                name="ck_opportunities_review_status",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(source_post__isnull=False)
                    | (models.Q(source_url__isnull=False) & ~models.Q(source_url=""))
                ),
                name="ck_opportunities_has_source",
            ),
            models.CheckConstraint(
                condition=models.Q(last_seen_at__gte=models.F("first_seen_at")),
                name="ck_opportunities_seen_window",
            ),
            models.CheckConstraint(
                condition=_precision_value_condition(
                    "open_value", "open_precision", allow_datetime=True
                ),
                name="ck_opportunities_open_precision",
            ),
            models.CheckConstraint(
                condition=_precision_value_condition(
                    "close_value", "close_precision", allow_datetime=True
                ),
                name="ck_opportunities_close_precision",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(extraction_confidence__isnull=True)
                    | (
                        models.Q(extraction_confidence__gte=0.0)
                        & models.Q(extraction_confidence__lte=1.0)
                    )
                ),
                name="ck_opportunities_extraction_conf",
            ),
        ]


class RareTypeCategoryAssignment(models.Model):
    CATEGORIES = (
        ("model-llm", "LLM model"),
        ("model-other", "Other AI model"),
        ("agent", "Agent"),
        ("harness", "Harness"),
        ("other", "Other"),
    )
    id = models.BigAutoField(primary_key=True)
    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name="rare_type_categories")
    brand = models.ForeignKey(
        Brand, on_delete=models.PROTECT, related_name="rare_type_categories",
        blank=True, null=True, to_field="nickname",
    )
    brand_discovery_candidate = models.ForeignKey(
        BrandDiscoveryCandidate, on_delete=models.PROTECT,
        related_name="rare_type_categories", blank=True, null=True,
    )
    category = models.CharField(max_length=32, choices=CATEGORIES)
    source_evidence = models.JSONField(default=dict)
    classification_version = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "rare_type_category_assignments"
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(brand__isnull=False, brand_discovery_candidate__isnull=True)
                    | models.Q(brand__isnull=True, brand_discovery_candidate__isnull=False)
                ), name="ck_rare_category_one_owner",
            ),
            models.UniqueConstraint(
                fields=["post", "brand", "category"],
                condition=models.Q(brand__isnull=False),
                name="uq_rare_category_post_brand",
            ),
            models.UniqueConstraint(
                fields=["post", "brand_discovery_candidate", "category"],
                condition=models.Q(brand_discovery_candidate__isnull=False),
                name="uq_rare_category_post_candidate",
            ),
        ]


class TargetedExtractionState(models.Model):
    STATUSES = (
        ("pending", "Pending"),
        ("succeeded", "Succeeded"),
        ("failed", "Failed"),
    )

    id = models.BigAutoField(primary_key=True)
    post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        related_name="targeted_extraction_states",
        db_column="post_id",
        to_field="tweet_id",
    )
    role = models.CharField(max_length=64)
    status = models.CharField(max_length=16, choices=STATUSES, default="pending")
    content_identity = models.CharField(max_length=64)
    model = models.TextField()
    prompt_version = models.CharField(max_length=64)
    attempts = models.PositiveIntegerField(default=0)
    result_hash = models.CharField(max_length=64, blank=True, null=True)
    last_error_code = models.CharField(max_length=128, blank=True, default="")
    last_attempted_at = models.DateTimeField(blank=True, null=True)
    completed_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "targeted_extraction_states"
        indexes = [
            models.Index(fields=["status", "role"], name="idx_target_extract_due")
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(status__in=["pending", "succeeded", "failed"]),
                name="ck_target_extract_status",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    role__in=[
                        "event_extraction",
                        "opportunity_extraction",
                        "job_listing_extraction",
                        "personnel_change_extraction",
                        "profile_affiliation_extraction",
                        "model_release_extraction",
                    ]
                ),
                name="ck_target_extract_role",
            ),
            models.UniqueConstraint(
                fields=["post", "role"], name="uq_target_extract_post_role"
            ),
        ]


class TargetedExtractionAttempt(models.Model):
    OUTCOMES = (
        ("succeeded", "Succeeded"),
        ("failed", "Failed"),
    )

    id = models.BigAutoField(primary_key=True)
    state = models.ForeignKey(
        TargetedExtractionState,
        on_delete=models.CASCADE,
        related_name="attempt_events",
    )
    attempt_identity = models.CharField(max_length=64, unique=True)
    attempted_at = models.DateTimeField()
    outcome = models.CharField(max_length=16, choices=OUTCOMES)
    model = models.TextField()
    prompt_version = models.CharField(max_length=64)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    latency_ms = models.PositiveIntegerField(default=0)
    error_code = models.CharField(max_length=128, blank=True, default="")

    class Meta:
        db_table = "targeted_extraction_attempts"
        ordering = ["attempted_at", "id"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(outcome__in=["succeeded", "failed"]),
                name="ck_target_attempt_outcome",
            )
        ]


# ============================================================================
# Rare-type extra-search durable ledgers
# ============================================================================


class RareTypeSearchDailyBudget(models.Model):
    """One locked accounting row for a rare-search lane and UTC day."""

    usage_date = models.DateField()
    lane = models.CharField(max_length=64)
    search_credits_reserved = models.PositiveIntegerField(default=0)
    search_credits_accounted = models.PositiveIntegerField(default=0)
    decision_usd_reserved = models.DecimalField(
        max_digits=16, decimal_places=9, default=0
    )
    decision_usd_accounted = models.DecimalField(
        max_digits=16, decimal_places=9, default=0
    )
    decision_usd_confirmed = models.DecimalField(
        max_digits=16, decimal_places=9, default=0
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "rare_type_search_daily_budgets"
        constraints = [
            models.UniqueConstraint(
                fields=["usage_date", "lane"], name="uq_rare_budget_day_lane"
            ),
            models.CheckConstraint(
                condition=models.Q(decision_usd_reserved__gte=0),
                name="ck_rare_budget_dec_reserved",
            ),
            models.CheckConstraint(
                condition=models.Q(decision_usd_accounted__gte=0),
                name="ck_rare_budget_dec_accounted",
            ),
            models.CheckConstraint(
                condition=models.Q(decision_usd_confirmed__gte=0),
                name="ck_rare_budget_dec_confirmed",
            ),
        ]


class RareTypeSearchRun(models.Model):
    """Irreversible entitlement for one paid rare-search time slot."""

    class Status(models.TextChoices):
        RESERVED = "reserved", "Reserved"
        DISPATCHED = "dispatched", "Dispatched"
        RETURNED = "returned", "Returned"
        EMPTY = "empty", "Empty"
        FAILED = "failed", "Failed"
        USAGE_UNKNOWN = "usage_unknown", "Usage unknown"

    lane = models.CharField(max_length=64)
    slot_start = models.DateTimeField()
    daily_budget = models.ForeignKey(
        RareTypeSearchDailyBudget,
        on_delete=models.PROTECT,
        related_name="search_runs",
    )
    source_query = models.ForeignKey(
        SearchQuery,
        on_delete=models.PROTECT,
        related_name="rare_type_search_runs",
    )
    query_string = models.TextField()
    query_hash = models.CharField(max_length=64)
    query_version = models.CharField(max_length=128)
    window_start = models.DateTimeField()
    window_end = models.DateTimeField()
    attempted_start = models.DateTimeField()
    attempted_end = models.DateTimeField()
    complete_start = models.DateTimeField(blank=True, null=True)
    complete_end = models.DateTimeField(blank=True, null=True)
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.RESERVED
    )
    request_count = models.PositiveSmallIntegerField(default=0)
    raw_result_count = models.PositiveIntegerField(blank=True, null=True)
    normalized_result_count = models.PositiveIntegerField(blank=True, null=True)
    reserved_credits = models.PositiveIntegerField(default=300)
    estimated_credits = models.PositiveIntegerField(blank=True, null=True)
    confirmed_credits = models.PositiveIntegerField(blank=True, null=True)
    decision_usd_reserved = models.DecimalField(
        max_digits=16, decimal_places=9, default=0
    )
    decision_usd_accounted = models.DecimalField(
        max_digits=16, decimal_places=9, default=0
    )
    decision_usd_confirmed = models.DecimalField(
        max_digits=16, decimal_places=9, default=0
    )
    has_coverage_gap = models.BooleanField(default=False)
    gap_start = models.DateTimeField(blank=True, null=True)
    gap_end = models.DateTimeField(blank=True, null=True)
    gap_reason = models.CharField(max_length=128, blank=True, default="")
    truncated = models.BooleanField(default=False)
    error_code = models.CharField(max_length=128, blank=True, default="")
    error_detail = models.TextField(blank=True, default="")
    environment = models.CharField(max_length=64)
    release_sha = models.CharField(max_length=64)
    reserved_at = models.DateTimeField()
    dispatched_at = models.DateTimeField(blank=True, null=True)
    returned_at = models.DateTimeField(blank=True, null=True)
    finished_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "rare_type_search_runs"
        constraints = [
            models.UniqueConstraint(
                fields=["lane", "slot_start"], name="uq_rare_run_lane_slot"
            ),
            models.CheckConstraint(
                condition=models.Q(
                    status__in=[
                        "reserved",
                        "dispatched",
                        "returned",
                        "empty",
                        "failed",
                        "usage_unknown",
                    ]
                ),
                name="ck_rare_run_status",
            ),
            models.CheckConstraint(
                condition=models.Q(window_end__gt=models.F("window_start")),
                name="ck_rare_run_window",
            ),
            models.CheckConstraint(
                condition=models.Q(attempted_end__gt=models.F("attempted_start")),
                name="ck_rare_run_attempted_window",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(complete_start__isnull=True, complete_end__isnull=True)
                    | models.Q(
                        complete_start__isnull=False,
                        complete_end__isnull=False,
                        complete_end__gt=models.F("complete_start"),
                    )
                ),
                name="ck_rare_run_complete_window",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        has_coverage_gap=False,
                        gap_start__isnull=True,
                        gap_end__isnull=True,
                        gap_reason="",
                    )
                    | models.Q(
                        has_coverage_gap=True,
                        gap_start__isnull=False,
                        gap_end__isnull=False,
                        gap_end__gt=models.F("gap_start"),
                        gap_reason__gt="",
                    )
                ),
                name="ck_rare_run_gap_shape",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(status="reserved", dispatched_at__isnull=True, request_count=0)
                    | models.Q(
                        status__in=["dispatched", "returned", "empty", "usage_unknown"],
                        dispatched_at__isnull=False,
                        request_count=1,
                    )
                    | models.Q(status="failed", request_count__in=[0, 1])
                ),
                name="ck_rare_run_dispatch_shape",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        status__in=["reserved", "dispatched"],
                        raw_result_count__isnull=True,
                        normalized_result_count__isnull=True,
                        estimated_credits__isnull=True,
                        confirmed_credits__isnull=True,
                        returned_at__isnull=True,
                    )
                    | models.Q(
                        status="returned",
                        raw_result_count__isnull=False,
                        raw_result_count__gt=0,
                        normalized_result_count__isnull=False,
                        normalized_result_count__lte=models.F("raw_result_count"),
                        estimated_credits__isnull=False,
                        returned_at__isnull=False,
                    )
                    | models.Q(
                        status="empty",
                        raw_result_count__isnull=False,
                        raw_result_count=0,
                        normalized_result_count__isnull=False,
                        normalized_result_count=0,
                        estimated_credits__isnull=False,
                        returned_at__isnull=False,
                    )
                    | models.Q(status__in=["failed", "usage_unknown"])
                ),
                name="ck_rare_run_result_shape",
            ),
            models.CheckConstraint(
                condition=models.Q(decision_usd_reserved__gte=0),
                name="ck_rare_run_dec_reserved",
            ),
            models.CheckConstraint(
                condition=models.Q(decision_usd_accounted__gte=0),
                name="ck_rare_run_dec_accounted",
            ),
            models.CheckConstraint(
                condition=models.Q(decision_usd_confirmed__gte=0),
                name="ck_rare_run_dec_confirmed",
            ),
        ]
        indexes = [
            models.Index(fields=["lane", "-attempted_end"], name="idx_rare_run_attempted"),
            models.Index(fields=["status", "slot_start"], name="idx_rare_run_status_slot"),
        ]


class RareTypeDecisionProcessingCycle(models.Model):
    """Current 15-minute processing slot that funds Jev attempts."""

    lane = models.CharField(max_length=64)
    environment = models.CharField(max_length=16)
    slot_start = models.DateTimeField()
    usage_date = models.DateField()
    daily_budget = models.ForeignKey(
        RareTypeSearchDailyBudget,
        on_delete=models.PROTECT,
        related_name="decision_processing_cycles",
    )
    attempts_reserved = models.PositiveSmallIntegerField(default=0)
    attempts_accounted = models.PositiveSmallIntegerField(default=0)
    attempts_in_flight = models.PositiveSmallIntegerField(default=0)
    decision_usd_reserved = models.DecimalField(
        max_digits=16, decimal_places=9, default=0
    )
    decision_usd_accounted = models.DecimalField(
        max_digits=16, decimal_places=9, default=0
    )
    decision_usd_confirmed = models.DecimalField(
        max_digits=16, decimal_places=9, default=0
    )
    allocation_started_at = models.DateTimeField()
    allocation_deadline = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "rare_type_decision_processing_cycles"
        constraints = [
            models.UniqueConstraint(
                fields=["lane", "environment", "slot_start"],
                name="uq_rare_dec_cycle_slot",
            ),
            models.CheckConstraint(
                condition=models.Q(environment__in=["normal", "staging"]),
                name="ck_rare_dec_cycle_environment",
            ),
            models.CheckConstraint(
                condition=models.Q(decision_usd_reserved__gte=0),
                name="ck_rare_dec_cycle_reserved",
            ),
            models.CheckConstraint(
                condition=models.Q(decision_usd_accounted__gte=0),
                name="ck_rare_dec_cycle_accounted",
            ),
            models.CheckConstraint(
                condition=models.Q(decision_usd_confirmed__gte=0),
                name="ck_rare_dec_cycle_confirmed",
            ),
            models.CheckConstraint(
                condition=models.Q(attempts_in_flight__lte=2),
                name="ck_rare_dec_cycle_inflight",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    allocation_deadline__gt=models.F("allocation_started_at")
                ),
                name="ck_rare_dec_cycle_allocation",
            ),
        ]


class RareTypeDecision(models.Model):
    """Versioned, reusable Jev interpretation identity and claim state."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        CLAIMED = "claimed", "Claimed"
        COMPLETED = "completed", "Completed"
        REVIEW_NEEDED = "review_needed", "Review needed"
        FAILED = "failed", "Failed"

    class GateOutcome(models.TextChoices):
        KEPT = "kept", "Kept"
        JUNK = "junk", "Junk"
        REVIEW_NEEDED = "review_needed", "Review needed"

    provider_post_id = models.TextField()
    content_hash = models.CharField(max_length=64)
    model = models.CharField(max_length=255)
    question_version = models.CharField(max_length=128)
    threshold_version = models.CharField(max_length=128)
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.PENDING
    )
    response_id = models.CharField(max_length=255, blank=True, default="")
    probabilities = models.JSONField(default=dict)
    derived_types = models.JSONField(default=list)
    gate_outcome = models.CharField(
        max_length=16, choices=GateOutcome.choices, blank=True, default=""
    )
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    cost_usd = models.DecimalField(max_digits=16, decimal_places=9, default=0)
    latency_ms = models.PositiveIntegerField(blank=True, null=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(blank=True, null=True)
    last_error_code = models.CharField(max_length=128, blank=True, default="")
    claim_owner = models.CharField(max_length=128, blank=True, default="")
    claim_fence = models.PositiveIntegerField(default=0)
    claimed_at = models.DateTimeField(blank=True, null=True)
    claim_expires_at = models.DateTimeField(blank=True, null=True)
    completed_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "rare_type_decisions"
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "provider_post_id",
                    "content_hash",
                    "model",
                    "question_version",
                    "threshold_version",
                ],
                name="uq_rare_decision_identity",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    status__in=[
                        "pending",
                        "claimed",
                        "completed",
                        "review_needed",
                        "failed",
                    ]
                ),
                name="ck_rare_decision_status",
            ),
            models.CheckConstraint(
                condition=models.Q(attempts__lte=2),
                name="ck_rare_decision_attempts",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        status="claimed",
                        claim_owner__gt="",
                        claim_fence__gt=0,
                        claimed_at__isnull=False,
                        claim_expires_at__isnull=False,
                        claim_expires_at__gt=models.F("claimed_at"),
                    )
                    | (
                        ~models.Q(status="claimed")
                        & models.Q(
                            claim_owner="",
                            claimed_at__isnull=True,
                            claim_expires_at__isnull=True,
                        )
                    )
                ),
                name="ck_rare_decision_claim_shape",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        status="completed",
                        completed_at__isnull=False,
                    )
                    | (~models.Q(status="completed") & models.Q(completed_at__isnull=True))
                ),
                name="ck_rare_decision_complete_shape",
            ),
            models.CheckConstraint(
                condition=models.Q(cost_usd__gte=0),
                name="ck_rare_decision_cost",
            ),
        ]
        indexes = [
            models.Index(
                fields=["status", "next_attempt_at"], name="idx_rare_decision_due"
            ),
            models.Index(
                fields=["provider_post_id"], name="idx_rare_decision_post"
            ),
        ]


class RareTypeDecisionAttempt(models.Model):
    """Fenced, one-settlement funding record for a physical Jev attempt."""

    class State(models.TextChoices):
        RESERVED = "reserved", "Reserved"
        SENT = "sent", "Sent"
        SETTLED = "settled", "Settled"
        RETAINED = "retained", "Retained"

    decision = models.ForeignKey(
        RareTypeDecision, on_delete=models.PROTECT, related_name="attempt_events"
    )
    processing_cycle = models.ForeignKey(
        RareTypeDecisionProcessingCycle,
        on_delete=models.PROTECT,
        related_name="attempt_events",
    )
    fence = models.PositiveIntegerField()
    state = models.CharField(
        max_length=16, choices=State.choices, default=State.RESERVED
    )
    reserved_usd = models.DecimalField(max_digits=16, decimal_places=9)
    accounted_usd = models.DecimalField(
        max_digits=16, decimal_places=9, default=0
    )
    confirmed_usd = models.DecimalField(
        max_digits=16, decimal_places=9, blank=True, null=True
    )
    error_code = models.CharField(max_length=128, blank=True, default="")
    response_id = models.CharField(max_length=255, blank=True, default="")
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    reserved_at = models.DateTimeField()
    sent_at = models.DateTimeField(blank=True, null=True)
    settled_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "rare_type_decision_attempts"
        constraints = [
            models.UniqueConstraint(
                fields=["decision", "fence"], name="uq_rare_dec_attempt_fence"
            ),
            models.CheckConstraint(
                condition=models.Q(
                    state__in=["reserved", "sent", "settled", "retained"]
                ),
                name="ck_rare_dec_attempt_state",
            ),
            models.CheckConstraint(
                condition=models.Q(reserved_usd__gt=0),
                name="ck_rare_dec_attempt_reserved",
            ),
            models.CheckConstraint(
                condition=models.Q(accounted_usd__gte=0),
                name="ck_rare_dec_attempt_accounted",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(confirmed_usd__isnull=True)
                    | models.Q(confirmed_usd__gte=0)
                ),
                name="ck_rare_dec_attempt_confirmed",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(state="reserved", sent_at__isnull=True)
                    | models.Q(
                        state__in=["sent", "settled", "retained"],
                        sent_at__isnull=False,
                    )
                ),
                name="ck_rare_dec_attempt_send_shape",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(state="settled", settled_at__isnull=False)
                    | (~models.Q(state="settled") & models.Q(settled_at__isnull=True))
                ),
                name="ck_rare_dec_attempt_settle_shape",
            ),
        ]


class RareTypeSearchHit(models.Model):
    """Durable inbox row for one already-paid provider result."""

    class GateState(models.TextChoices):
        DECISION_PENDING = "decision_pending", "Decision pending"
        KEPT = "kept", "Kept"
        JUNK = "junk", "Junk"
        REVIEW_NEEDED = "review_needed", "Review needed"
        PROVIDER_FAILED = "provider_failed", "Provider failed"
        EXPIRED_UNPROCESSED = "expired_unprocessed", "Expired unprocessed"

    run = models.ForeignKey(
        RareTypeSearchRun, on_delete=models.PROTECT, related_name="hits"
    )
    provider_post_id = models.TextField()
    content_hash = models.CharField(max_length=64)
    original_text = models.TextField(blank=True, default="")
    public_payload = models.JSONField(default=dict)
    payload_expires_at = models.DateTimeField()
    payload_expired_at = models.DateTimeField(blank=True, null=True)
    source_query_hash = models.CharField(max_length=64)
    source_query_version = models.CharField(max_length=128)
    source_window_start = models.DateTimeField()
    source_window_end = models.DateTimeField()
    gate_state = models.CharField(
        max_length=24, choices=GateState.choices, default=GateState.DECISION_PENDING
    )
    decision = models.ForeignKey(
        RareTypeDecision,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="hits",
    )
    post = models.ForeignKey(
        Post,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="rare_type_search_hits",
        db_column="post_id",
        to_field="tweet_id",
    )
    fetched_at = models.DateTimeField()
    gate_completed_at = models.DateTimeField(blank=True, null=True)
    post_persisted_at = models.DateTimeField(blank=True, null=True)
    classified_at = models.DateTimeField(blank=True, null=True)
    extracted_at = models.DateTimeField(blank=True, null=True)
    first_visible_at = models.DateTimeField(blank=True, null=True)
    last_error_code = models.CharField(max_length=128, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "rare_type_search_hits"
        constraints = [
            models.UniqueConstraint(
                fields=["run", "provider_post_id"], name="uq_rare_hit_run_post"
            ),
            models.CheckConstraint(
                condition=models.Q(
                    gate_state__in=[
                        "decision_pending",
                        "kept",
                        "junk",
                        "review_needed",
                        "provider_failed",
                        "expired_unprocessed",
                    ]
                ),
                name="ck_rare_hit_gate_state",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    source_window_end__gt=models.F("source_window_start")
                ),
                name="ck_rare_hit_source_window",
            ),
            models.CheckConstraint(
                condition=models.Q(payload_expires_at__gt=models.F("fetched_at")),
                name="ck_rare_hit_payload_expiry",
            ),
        ]
        indexes = [
            models.Index(fields=["gate_state", "fetched_at"], name="idx_rare_hit_gate_due"),
            models.Index(fields=["provider_post_id"], name="idx_rare_hit_post"),
            models.Index(fields=["payload_expires_at"], name="idx_rare_hit_expiry"),
        ]


class CollectionScopeRareHit(models.Model):
    """A saved rare-type hit selected by a collection scope, including replay."""

    pk = models.CompositePrimaryKey("scope_run", "rare_hit")
    scope_run = models.ForeignKey(
        "CollectionScopeRun", on_delete=models.PROTECT,
        related_name="rare_hit_memberships",
    )
    rare_hit = models.ForeignKey(
        RareTypeSearchHit, on_delete=models.PROTECT,
        related_name="collection_scopes",
    )

    class Meta:
        db_table = "collection_scope_rare_hits"


# Shared taxonomy and external measurements. Provider facts never rewrite catalog identity.
class DataSource(models.Model):
    id = models.CharField(max_length=32, primary_key=True)
    name = models.CharField(max_length=128)
    source_type = models.CharField(max_length=32)
    enabled = models.BooleanField(default=False)
    metadata = models.JSONField(default=dict)
    website_url = models.URLField(max_length=2048,default="")
    identifier_normalizer = models.CharField(max_length=32,default="exact-v1")
    adapter_key = models.CharField(max_length=64,null=True)
    dispatch_max_requests = models.PositiveIntegerField(default=100, db_default=100)
    dispatch_max_bytes = models.PositiveBigIntegerField(default=8 * 1024 * 1024, db_default=8 * 1024 * 1024)
    dispatch_max_seconds = models.PositiveIntegerField(default=300, db_default=300)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = 'data_sources'
        indexes = [models.Index(fields=["source_type"],name="idx_source_type")]
        constraints = [
            models.CheckConstraint(condition=models.Q(source_type__in=["benchmark","model_adoption","social","career_site"]),name="ck_source_type"),
            models.CheckConstraint(condition=models.Q(enabled=False)|(models.Q(adapter_key__isnull=False)&~models.Q(adapter_key="")),name="ck_source_enabled_adapter"),
            models.CheckConstraint(
                condition=models.Q(
                    dispatch_max_requests__gte=1, dispatch_max_requests__lte=10000,
                    dispatch_max_bytes__gte=1, dispatch_max_bytes__lte=33554432,
                    dispatch_max_seconds__gte=1, dispatch_max_seconds__lte=3600,
                ),
                name="ck_source_dispatch_limits",
            ),
        ]


class SourceDataset(models.Model):
    """A feed/archive qualified by measurement source, not publisher or host."""

    source = models.ForeignKey(DataSource, on_delete=models.PROTECT, related_name="datasets")
    code = models.CharField(max_length=256)

    class Meta:
        db_table = "source_datasets"
        constraints = [
            models.UniqueConstraint(fields=["source", "code"], name="uq_source_dataset_code"),
            models.CheckConstraint(condition=~models.Q(code=""), name="ck_source_dataset_code"),
        ]


class TaxonomyVersion(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    version_hash = models.CharField(max_length=64, unique=True)
    snapshot = models.JSONField()
    reviewed_by = models.TextField()
    created_at = models.DateTimeField(default=timezone.now)
    reviewed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = 'taxonomy_versions'
        constraints = [models.CheckConstraint(condition=models.Q(version_hash__regex=r'^[0-9a-f]{64}$'), name='ck_taxonomy_hash')]


class ProductGroup(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    group_key = models.CharField(max_length=128, unique=True)
    name = models.TextField()
    description = models.TextField(default='')
    group_kind = models.CharField(max_length=32, default='series')
    rule_kind = models.CharField(max_length=32, default='manual')
    root_product = models.ForeignKey(Product, to_field='product_key', db_column='root_product_key', null=True, on_delete=models.PROTECT)
    rule_version = models.PositiveSmallIntegerField(default=1)
    rule_configuration = models.JSONField(default=dict)
    rule_taxonomy_version = models.ForeignKey(TaxonomyVersion, on_delete=models.PROTECT)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'product_groups'
        constraints = [
            models.CheckConstraint(condition=models.Q(group_kind__in=['series','family','collection']), name='ck_product_group_kind'),
            models.CheckConstraint(condition=models.Q(rule_version__gt=0), name='ck_product_group_rule_version'),
            models.CheckConstraint(condition=(models.Q(rule_kind='manual',root_product__isnull=True) | models.Q(rule_kind='new_version_chain',root_product__isnull=False)), name='ck_product_group_rule_root'),
        ]


class ProductRelationship(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    taxonomy_version = models.ForeignKey(TaxonomyVersion, on_delete=models.PROTECT)
    parent_product = models.ForeignKey(Product, to_field='product_key', db_column='parent_product_key', related_name='child_relationships', on_delete=models.PROTECT)
    child_product = models.ForeignKey(Product, to_field='product_key', db_column='child_product_key', related_name='parent_relationships', on_delete=models.PROTECT)
    product_relationship_type = models.ForeignKey(ProductRelationshipType, on_delete=models.PROTECT)
    source = models.ForeignKey(DataSource, null=True, on_delete=models.PROTECT)
    evidence_method = models.CharField(max_length=32, default='source_reported')
    evidence = models.JSONField()
    observed_at = models.DateTimeField(default=timezone.now)
    reviewed_by = models.TextField()
    reviewed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = 'product_relationships'
        constraints: ClassVar[list] = [
            models.UniqueConstraint(fields=['taxonomy_version','parent_product','child_product','product_relationship_type'],name='uq_product_relationship'),
            models.CheckConstraint(condition=~models.Q(parent_product=models.F('child_product')),name='ck_product_relationship_self'),
            models.CheckConstraint(condition=models.Q(evidence_method__in=['source_reported','publisher_declared','provider_inferred','artifact_verified','our_inference']),name='ck_product_relationship_method'),
        ]
        indexes: ClassVar[list] = [models.Index(fields=['taxonomy_version','parent_product','product_relationship_type']),models.Index(fields=['taxonomy_version','child_product','product_relationship_type'])]


class ProductGroupMembership(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    taxonomy_version = models.ForeignKey(TaxonomyVersion, on_delete=models.PROTECT)
    group = models.ForeignKey(ProductGroup, on_delete=models.PROTECT)
    product = models.ForeignKey(Product, to_field='product_key', db_column='product_key', on_delete=models.PROTECT)
    membership_status = models.CharField(max_length=16)
    membership_method = models.CharField(max_length=24)
    rule_version = models.PositiveSmallIntegerField(null=True)
    evidence = models.JSONField(default=dict)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = 'product_group_memberships'
        constraints = [
            models.UniqueConstraint(fields=['taxonomy_version','group','product'],name='uq_product_group_membership'),
            models.CheckConstraint(condition=(models.Q(membership_method='manual_include',membership_status='included',rule_version__isnull=True)|models.Q(membership_method='manual_exclude',membership_status='excluded',rule_version__isnull=True)|models.Q(membership_method='rule_generated',membership_status='included',rule_version__gt=0)),name='ck_product_group_membership'),
        ]
        indexes=[models.Index(fields=['taxonomy_version','group','membership_status'])]


class MeasurementSubject(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    subject_kind = models.CharField(max_length=16)
    company = models.OneToOneField(Company,null=True,on_delete=models.PROTECT,related_name='measurement_subject')
    brand = models.OneToOneField(Brand,null=True,on_delete=models.PROTECT,related_name='measurement_subject')
    product_group = models.OneToOneField(ProductGroup,null=True,on_delete=models.PROTECT,related_name='subject')
    product = models.OneToOneField(Product,to_field='product_key',db_column='product_key',null=True,on_delete=models.PROTECT,related_name='measurement_subject')
    account = models.OneToOneField(Account, null=True, on_delete=models.PROTECT, related_name='measurement_subject')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = 'measurement_subjects'
        constraints=[models.CheckConstraint(condition=(
            models.Q(account__isnull=True,subject_kind='company',company__isnull=False,brand__isnull=True,product_group__isnull=True,product__isnull=True)|
            models.Q(account__isnull=True,subject_kind='brand',company__isnull=True,brand__isnull=False,product_group__isnull=True,product__isnull=True)|
            models.Q(account__isnull=True,subject_kind='product_group',company__isnull=True,brand__isnull=True,product_group__isnull=False,product__isnull=True)|
            models.Q(account__isnull=True,subject_kind='product',company__isnull=True,brand__isnull=True,product_group__isnull=True,product__isnull=False)
            |models.Q(subject_kind='account',account__isnull=False,company__isnull=True,brand__isnull=True,product_group__isnull=True,product__isnull=True)
        ),name='ck_measurement_subject_target')]


class SubjectRelationship(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    taxonomy_version = models.ForeignKey(TaxonomyVersion,on_delete=models.PROTECT)
    parent_subject = models.ForeignKey(MeasurementSubject,on_delete=models.PROTECT,related_name='outgoing_relationships')
    child_subject = models.ForeignKey(MeasurementSubject,on_delete=models.PROTECT,related_name='incoming_relationships')
    relation_kind = models.CharField(max_length=32)
    effective_from_date = models.DateField(null=True)
    effective_to_date = models.DateField(null=True)
    effective_date_precision = models.CharField(max_length=16,default='unknown')
    evidence = models.JSONField()

    class Meta:
        db_table = 'subject_relationships'
        constraints=[
            models.UniqueConstraint(fields=['taxonomy_version','parent_subject','child_subject','relation_kind'],name='uq_subject_relationship'),
            models.CheckConstraint(condition=~models.Q(parent_subject=models.F('child_subject')),name='ck_subject_relationship_self'),
            models.CheckConstraint(condition=models.Q(relation_kind__in=['owns','offers']),name='ck_subject_relationship_kind'),
            models.CheckConstraint(condition=models.Q(effective_date_precision__in=['day','unknown']),name='ck_subject_date_precision'),
            models.CheckConstraint(condition=models.Q(effective_from_date__isnull=True)|models.Q(effective_to_date__isnull=True)|models.Q(effective_to_date__gt=models.F('effective_from_date')),name='ck_subject_date_order'),
        ]


class PostSubjectAttribution(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    post = models.ForeignKey(Post,on_delete=models.PROTECT)
    subject = models.ForeignKey(MeasurementSubject,on_delete=models.PROTECT)
    taxonomy_version = models.ForeignKey(TaxonomyVersion,on_delete=models.PROTECT)
    assertion_key = models.CharField(max_length=64)
    attribution_kind = models.CharField(max_length=24)
    observed_name = models.TextField()
    policy_version = models.CharField(max_length=128)
    evidence = models.JSONField()
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = 'post_subject_attributions'
        constraints=[
            models.UniqueConstraint(fields=['post','subject','taxonomy_version','policy_version','assertion_key'],name='uq_post_subject_assertion'),
            models.CheckConstraint(condition=models.Q(attribution_kind__in=['direct_mention','legacy_brand']),name='ck_post_subject_kind'),
            models.CheckConstraint(condition=models.Q(assertion_key__regex=r'^[0-9a-f]{64}$'),name='ck_post_subject_assertion_hash'),
        ]
        indexes=[models.Index(fields=['subject','taxonomy_version','post'])]

class MetricType(models.Model):
    id = models.CharField(max_length=32, primary_key=True)
    name = models.CharField(max_length=128)
    description = models.TextField(default="")

    class Meta:
        db_table = "metric_types"


class SourceMetric(models.Model):
    source = models.ForeignKey(DataSource, on_delete=models.PROTECT)
    metric_type = models.ForeignKey(MetricType, on_delete=models.PROTECT)
    metric_key = models.CharField(max_length=64)
    version = models.PositiveSmallIntegerField()
    name = models.CharField(max_length=128)
    unit_reference = models.ForeignKey(
        MeasurementUnit, db_column="unit_id", on_delete=models.PROTECT,
        related_name="metric_definitions",
    )
    value_kind = models.CharField(max_length=16)
    quantity_form = models.CharField(max_length=16)
    value_role = models.CharField(max_length=32, default="value")
    measurement_kind = models.CharField(max_length=24)
    window_mode = models.CharField(max_length=16, default="none")
    window_amount = models.DecimalField(max_digits=12, decimal_places=3, null=True)
    window_unit_reference = models.ForeignKey(
        MeasurementUnit, db_column="window_unit_id", null=True,
        on_delete=models.PROTECT, related_name="metric_window_definitions",
    )
    window_duration_basis = models.CharField(max_length=16, default="none")
    window_alignment = models.CharField(max_length=32, null=True)
    source_timezone_reference = models.ForeignKey(
        TimeZone, db_column="source_timezone_id", null=True, on_delete=models.PROTECT
    )
    required = models.BooleanField(default=True)
    definition_metadata = models.JSONField(default=dict)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "metrics"
        indexes = [
            models.Index(
                fields=["metric_type", "source"], name="idx_metric_type_source"
            )
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["source", "metric_key", "version"],
                name="uq_source_metric_version",
            ),
            models.CheckConstraint(
                condition=models.Q(version__gt=0), name="ck_metric_version"
            ),
            models.CheckConstraint(
                condition=models.Q(value_kind__in=["integer", "float"]),
                name="ck_metric_value_kind",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    quantity_form__in=[
                        "count",
                        "score",
                        "rank",
                        "variance",
                        "ratio",
                        "monetary",
                    ]
                ),
                name="ck_metric_quantity",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    value_role__in=["value", "lower_bound", "upper_bound"]
                ),
                name="ck_metric_value_role",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        measurement_kind="state",
                        window_mode="none",
                        window_duration_basis="none",
                        window_amount__isnull=True,
                        window_unit_reference__isnull=True,
                        window_alignment__isnull=True,
                    )
                    | models.Q(
                        measurement_kind="flow",
                        window_mode="since_origin",
                        window_duration_basis="none",
                        window_amount__isnull=True,
                        window_unit_reference__isnull=True,
                        window_alignment__isnull=True,
                    )
                    | (
                        models.Q(
                            measurement_kind="flow",
                            window_mode__in=["rolling", "calendar", "fixed"],
                            window_amount__gt=0,
                            window_amount__lt=1000000000,
                            window_amount__isnull=False,
                            window_unit_reference__in=["day", "second"],
                            window_unit_reference__isnull=False,
                            window_duration_basis__in=["calendar", "fixed", "unknown"],
                        )
                        & (
                            models.Q(
                                window_mode="calendar",
                                window_alignment__in=[
                                    "source_local_midnight",
                                    "provider_defined",
                                ],
                                window_alignment__isnull=False,
                            )
                            | (
                                models.Q(window_alignment__isnull=True)
                                & ~models.Q(window_mode="calendar")
                            )
                        )
                    )
                ),
                name="ck_metric_kind_window",
            ),
        ]


class MetricCollectionContract(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    taxonomy_version = models.ForeignKey(TaxonomyVersion, on_delete=models.PROTECT)
    contract_hash = models.CharField(max_length=64, unique=True)
    catalog_hash = models.CharField(max_length=64)
    mapping_hash = models.CharField(max_length=64)
    methodology_hash = models.CharField(max_length=64)
    schema_version = models.PositiveSmallIntegerField(default=1)
    catalog_snapshot = models.JSONField()
    source_configuration = models.JSONField()
    methodology = models.JSONField()
    reviewed_by = models.TextField()
    reviewed_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "metric_collection_contracts"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(schema_version__gt=0),
                name="ck_contract_schema_version",
            ),
            *[
                models.CheckConstraint(
                    condition=models.Q(**{field + "__regex": r"^[0-9a-f]{64}$"}),
                    name="ck_contract_" + field,
                )
                for field in (
                    "contract_hash",
                    "catalog_hash",
                    "mapping_hash",
                    "methodology_hash",
                )
            ],
        ]


class SourceSubjectMapping(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    purpose = models.CharField(max_length=16, default="metric", db_default="metric")
    contract = models.ForeignKey(
        MetricCollectionContract, on_delete=models.PROTECT, related_name="mappings", null=True
    )
    source = models.ForeignKey(DataSource, on_delete=models.PROTECT)
    source_subject_kind = models.CharField(max_length=32)
    identifier_scope = models.ForeignKey(SourceIdentifierNamespace, on_delete=models.PROTECT)
    external_identifier = models.CharField(max_length=256)
    normalized_identifier = models.CharField(max_length=256, db_collation="C")
    subject = models.ForeignKey(MeasurementSubject, on_delete=models.PROTECT)
    publisher_account = models.ForeignKey(
        Account, db_column="publisher_account_key", null=True, on_delete=models.PROTECT
    )
    mapping_hash = models.CharField(max_length=64)
    evidence_url = models.URLField(max_length=2048)
    identity_snapshot = models.JSONField(default=dict)
    identifier_metadata = models.JSONField(default=dict)
    reviewed_by = models.TextField()
    reviewed_at = models.DateTimeField(default=timezone.now)

    @property
    def identifier_scope_code(self):
        return self.identifier_scope.code if self.identifier_scope_id else None

    class Meta:
        db_table = "source_subject_mappings"
        indexes = [
            models.Index(
                fields=["contract", "subject"], name="idx_mapping_contract_subject"
            ),
            models.Index(
                fields=["source", "normalized_identifier"],
                name="idx_mapping_source_identifier",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "contract",
                    "source",
                    "source_subject_kind",
                    "identifier_scope",
                    "normalized_identifier",
                ],
                name="uq_source_subject_mapping",
                condition=models.Q(purpose="metric"),
            ),
            models.UniqueConstraint(
                fields=["source", "source_subject_kind", "identifier_scope", "normalized_identifier", "subject"],
                name="uq_catalog_subject_mapping", condition=models.Q(purpose="catalog"),
            ),
            models.CheckConstraint(
                condition=models.Q(purpose="metric", contract__isnull=False) | models.Q(purpose="catalog", contract__isnull=True),
                name="ck_mapping_purpose_contract",
            ),
            models.CheckConstraint(
                condition=models.Q(purpose="metric") | (~models.Q(reviewed_by="") & ~models.Q(evidence_url="")),
                name="ck_catalog_mapping_review",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    source_subject_kind__in=["repository", "model", "lab", "account"]
                ),
                name="ck_mapping_subject_kind",
            ),
            models.CheckConstraint(
                condition=~models.Q(external_identifier="")
                & ~models.Q(normalized_identifier=""),
                name="ck_mapping_identifier",
            ),
            models.CheckConstraint(
                condition=models.Q(mapping_hash__regex=r"^[0-9a-f]{64}$"),
                name="ck_mapping_hash",
            ),
            models.CheckConstraint(
                condition=~models.Q(identifier_metadata__has_key="aliases"),
                name="ck_mapping_no_legacy_aliases",
            ),
        ]


class CollectionJob(models.Model):
    """Immutable collection instructions and mutable coordination pointers."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job_key = models.CharField(max_length=128, unique=True)
    source = models.ForeignKey(DataSource, on_delete=models.PROTECT)
    purpose = models.CharField(max_length=16)
    operation = models.CharField(max_length=64)
    mode = models.CharField(max_length=16)
    contract = models.ForeignKey(MetricCollectionContract, null=True, on_delete=models.PROTECT)
    definition = models.JSONField()
    definition_sha256 = models.CharField(max_length=64)
    instruction_version = models.PositiveSmallIntegerField(default=1, db_default=1)
    owner_kind = models.CharField(max_length=24, default="legacy_unresolved", db_default="legacy_unresolved")
    owner_account = models.ForeignKey(Account, null=True, on_delete=models.PROTECT, related_name="collection_jobs")
    campaign = models.ForeignKey("CollectionCampaign", null=True, on_delete=models.PROTECT, related_name="jobs")
    campaign_role = models.CharField(max_length=24, null=True)
    campaign_phase = models.CharField(max_length=24, null=True)
    origin_job = models.ForeignKey("self", null=True, on_delete=models.PROTECT, related_name="derived_jobs")
    numeric_contract = models.ForeignKey(MetricCollectionContract, null=True, on_delete=models.PROTECT, related_name="numeric_output_jobs")
    schedule_kind = models.CharField(max_length=24, null=True)
    schedule_driver = models.CharField(max_length=32, null=True)
    interval_seconds = models.PositiveIntegerField(null=True)
    daily_utc_hour = models.PositiveSmallIntegerField(null=True)
    max_requests = models.PositiveIntegerField(null=True)
    max_bytes = models.PositiveBigIntegerField(null=True)
    max_seconds = models.PositiveIntegerField(null=True)
    max_items = models.PositiveIntegerField(null=True)
    relational_sha256 = models.CharField(max_length=64, null=True)
    instructions_sealed_at = models.DateTimeField(null=True)
    routine_role = models.CharField(max_length=64, null=True)
    authority_enabled = models.BooleanField(default=False, db_default=False)
    legacy_archive = models.ForeignKey("CollectionEvidenceArchive", null=True, on_delete=models.PROTECT, related_name="legacy_jobs")
    state = models.CharField(max_length=16, default="paused")
    next_due_at = models.DateTimeField(null=True)
    next_retry_at = models.DateTimeField(null=True)
    active_run = models.ForeignKey("CollectionRun", null=True, on_delete=models.SET_NULL, related_name="active_jobs")
    last_attempt = models.ForeignKey("CollectionRun", null=True, on_delete=models.SET_NULL, related_name="attempt_jobs")
    last_attempt_attempt = models.ForeignKey("CollectionAttempt", null=True, on_delete=models.SET_NULL, related_name="last_attempt_jobs")
    last_success = models.ForeignKey("CollectionRun", null=True, on_delete=models.SET_NULL, related_name="successful_jobs")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def budgets(self):
        if self.instruction_version == 1:
            return self.definition["budgets"]
        return {key: getattr(self, "max_" + key) for key in ("requests", "bytes", "seconds", "items")}

    @property
    def schedule(self):
        if self.instruction_version == 1:
            return self.definition["schedule"]
        result = {"kind": self.schedule_kind, "driver": self.schedule_driver}
        if self.schedule_kind == "interval":
            result["seconds"] = self.interval_seconds
        elif self.schedule_kind == "daily_utc":
            result["hour"] = self.daily_utc_hour
        return result

    @property
    def scope(self):
        if "_runtime_scope" in self.__dict__:
            return self.__dict__["_runtime_scope"]
        if self.instruction_version == 1:
            return self.definition["scope"]
        from core.collection_instructions import scope_for_job

        return scope_for_job(self)

    @property
    def campaign_settings(self):
        if self.campaign_id is None:
            return self.definition.get("campaign", {}) if self.instruction_version == 1 else {}
        return {
            "kind": "backfiller-data-source-v1", "key": self.campaign.campaign_key,
            "cohort_hash": self.campaign.cohort_hash, "role": self.campaign_role,
            "phase": self.campaign_phase, "contract_partition": str(self.contract_id) if self.contract_id else None,
            "max_invocations": self.campaign.max_attempts, "max_requests": self.campaign.max_requests,
        }

    @property
    def instructions(self):
        """Compatibility input/report shape derived from the actual typed owners."""
        if self.instruction_version == 1:
            return self.definition
        result = {"version": 1, "scope": self.scope, "budgets": self.budgets, "schedule": self.schedule}
        if self.campaign_id:
            result["campaign"] = self.campaign_settings
        return result

    class Meta:
        db_table = "collection_jobs"
        indexes: ClassVar[list] = [
            models.Index(fields=["state", "next_due_at"], name="idx_collection_job_due"),
            models.Index(fields=["updated_at", "id"], name="idx_lineage_wakeup_ready",
                         condition=models.Q(operation="lineage_wakeup", state="ready", last_success__isnull=True)),
            models.Index(
                fields=["created_at", "id"],
                name="idx_rel_acq_ready_uncaptured",
                condition=models.Q(
                    operation="release_acquisition",
                    mode="manual",
                    state="ready",
                    last_success__isnull=True,
                ),
            ),
        ]
        constraints = [
            models.CheckConstraint(condition=(models.Q(purpose="metric", contract__isnull=False) | models.Q(purpose__in=["catalog", "content"], contract__isnull=True)), name="ck_collection_job_contract"),
            models.CheckConstraint(condition=models.Q(mode__in=["manual", "recurring", "historical"]), name="ck_collection_job_mode"),
            models.CheckConstraint(condition=models.Q(state__in=["paused", "ready", "completed", "cancelled"]), name="ck_collection_job_state"),
            models.CheckConstraint(condition=models.Q(state="ready") | models.Q(next_due_at__isnull=True, next_retry_at__isnull=True), name="ck_collection_job_idle_dates"),
            models.CheckConstraint(condition=models.Q(definition_sha256__regex=r"^[0-9a-f]{64}$"), name="ck_collection_job_hash"),
            models.CheckConstraint(condition=~models.Q(job_key=""), name="ck_collection_job_key"),
            models.UniqueConstraint(fields=["source", "contract"], condition=models.Q(authority_enabled=True, purpose="metric"), name="uq_collection_metric_authority"),
            models.UniqueConstraint(fields=["source", "routine_role", "owner_account"], condition=models.Q(authority_enabled=True, purpose="catalog"), nulls_distinct=False, name="uq_collection_role_authority"),
        ]


class CollectionRun(models.Model):
    # One recorded retry policy per logical run; NULL means it is unknown.
    content_run = models.ForeignKey("OriginalContentRun", null=True, db_index=False,
        on_delete=models.PROTECT, related_name="collection_runs")
    staging_retry_version = models.PositiveSmallIntegerField(null=True)
    staging_retry_phase = models.PositiveSmallIntegerField(null=True)
    staging_retry_cooldowns = models.PositiveSmallIntegerField(null=True)
    staging_retry_successes = models.PositiveSmallIntegerField(null=True)
    staging_retry_until = models.FloatField(null=True)
    staging_retry_failures = ArrayField(models.FloatField(), size=3, null=True)
    source_dataset = models.ForeignKey(SourceDataset, null=True, on_delete=models.PROTECT)
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    batch_id = models.UUIDField(default=uuid.uuid4)
    job = models.ForeignKey(CollectionJob, on_delete=models.PROTECT, related_name="runs")
    execution_state = models.CharField(max_length=16, default="pending", db_default="pending")
    coverage_state = models.CharField(max_length=16, default="pending", db_default="pending")
    continuation_of = models.ForeignKey("self", null=True, on_delete=models.PROTECT, related_name="continuations")
    scheduled_slot_at = models.DateTimeField(null=True)
    legacy_archive = models.ForeignKey("CollectionEvidenceArchive", null=True, on_delete=models.PROTECT, related_name="legacy_runs")
    lease_token = models.UUIDField(null=True)
    updated_at = models.DateTimeField(auto_now=True, null=True)
    ingestion_key = models.CharField(max_length=64, unique=True)
    status = models.CharField(max_length=16, default="running")
    started_at = models.DateTimeField(default=timezone.now)
    lease_expires_at = models.DateTimeField(null=True)
    observed_at = models.DateTimeField(null=True)
    completed_at = models.DateTimeField(null=True)
    source_as_of = models.DateTimeField(null=True)
    direct_ingestion = models.BooleanField(null=True)
    source_url = models.TextField(default="")
    source_metadata_archive = models.ForeignKey(
        "CollectionEvidenceArchive", null=True, on_delete=models.PROTECT,
        related_name="source_metadata_runs",
    )
    request_count = models.PositiveIntegerField(default=0)
    physical_bytes_received = models.PositiveBigIntegerField(null=True)
    selected_count = models.PositiveIntegerField(default=0)
    success_count = models.PositiveIntegerField(default=0)
    payload_sha256 = models.CharField(max_length=64, null=True)
    payload_archive = models.ForeignKey(
        "CollectionEvidenceArchive", null=True, on_delete=models.PROTECT,
        related_name="payload_runs",
    )
    error_code = models.CharField(max_length=64, null=True)

    @property
    def source(self):
        return self.job.source

    @property
    def source_id(self):
        return self.job.source_id

    @property
    def purpose(self):
        return self.job.purpose

    @property
    def contract(self):
        return self.job.contract

    @property
    def contract_id(self):
        return self.job.contract_id

    @property
    def scope(self):
        return self.job.scope

    class Meta:
        db_table = "collection_runs"
        indexes = [
            models.Index(fields=["content_run"], name="idx_chatter_collection_run"),
            models.Index(
                fields=["job", "status", "completed_at"],
                name="idx_metric_run_outcome",
            ),
            models.Index(fields=["batch_id"], name="idx_metric_run_batch"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    staging_retry_version__isnull=True, staging_retry_phase__isnull=True,
                    staging_retry_cooldowns__isnull=True, staging_retry_successes__isnull=True,
                    staging_retry_until__isnull=True, staging_retry_failures__isnull=True,
                ) | models.Q(
                    staging_retry_version__in=(1, 2), staging_retry_version__isnull=False,
                    staging_retry_phase__isnull=False, staging_retry_phase__lte=3,
                    staging_retry_cooldowns__isnull=False, staging_retry_cooldowns__lte=3,
                    staging_retry_successes__isnull=False, staging_retry_successes__lte=4,
                    staging_retry_until__isnull=False, staging_retry_until__gte=0,
                    staging_retry_until__lt=float("inf"),
                    staging_retry_failures__isnull=False, staging_retry_failures__len__lte=3,
                ),
                name="ck_run_staging_retry_shape",
            ),
            models.CheckConstraint(
                condition=models.Q(staging_retry_failures__isnull=True) | (
                    models.Q(IsNull(models.Func(
                        models.F("staging_retry_failures"), models.Value(None, output_field=models.FloatField()),
                        function="array_position", output_field=models.IntegerField(),
                    ), True))
                    & (models.Q(staging_retry_failures__len__lte=0) | models.Q(staging_retry_failures__0__gte=0, staging_retry_failures__0__lt=float("inf")))
                    & (models.Q(staging_retry_failures__len__lte=1) | models.Q(staging_retry_failures__1__gte=0, staging_retry_failures__1__lt=float("inf")))
                    & (models.Q(staging_retry_failures__len__lte=2) | models.Q(staging_retry_failures__2__gte=0, staging_retry_failures__2__lt=float("inf")))
                ),
                name="ck_run_staging_retry_times",
            ),
            models.CheckConstraint(
                condition=models.Q(staging_retry_failures__isnull=True)
                | models.Q(staging_retry_failures__len=0)
                | models.Q(Exact(models.Func(
                    models.F("staging_retry_failures"), models.Value(1),
                    function="array_lower", output_field=models.IntegerField(),
                ), models.Value(1))),
                name="ck_run_staging_retry_array_bounds",
            ),
            models.CheckConstraint(
                condition=models.Q(ingestion_key__regex=r"^[0-9a-f]{64}$"),
                name="ck_metric_ingestion_key",
            ),
            models.CheckConstraint(
                condition=models.Q(payload_sha256__isnull=True)
                | models.Q(payload_sha256__regex=r"^[0-9a-f]{64}$"),
                name="ck_run_payload_hash",
            ),
            models.CheckConstraint(
                condition=models.Q(job__isnull=True) | ~models.Q(status="running") | models.Q(lease_token__isnull=False, lease_expires_at__isnull=False),
                name="ck_collection_run_job_lease",
            ),
            models.CheckConstraint(
                condition=models.Q(success_count__lte=models.F("selected_count")),
                name="ck_run_success_count",
            ),
        ]


class CollectionObservation(models.Model):
    request = models.ForeignKey(
        "CollectionRequest", null=True, on_delete=models.PROTECT,
        related_name="received_appearances", db_index=False,
    )
    numeric_fields_explicit = models.BooleanField(null=True)
    receipt_ordinal = models.PositiveIntegerField(null=True)
    source_identifier_is_null = models.BooleanField(null=True)
    source_dataset = models.ForeignKey(SourceDataset, null=True, on_delete=models.PROTECT)
    input_set_sha256 = models.CharField(max_length=64, null=True)
    observation_kind = models.CharField(max_length=32, null=True)
    projection_kind = models.CharField(max_length=64, null=True)
    provider_revision = models.TextField(null=True)
    revision_conflict = models.BooleanField(null=True)
    config_key = models.CharField(max_length=128, null=True)
    category_key = models.CharField(max_length=128, null=True)
    coordinate_key = models.TextField(null=True)
    period_status = models.CharField(max_length=16, null=True)
    source_record_date = models.DateField(null=True)
    source_record_at = models.DateTimeField(null=True)
    original_retrieved_at = models.DateTimeField(null=True)
    archive_snapshot_date = models.DateField(null=True)
    reconstruction_date = models.DateField(null=True)
    history_reconstructed = models.BooleanField(null=True)
    secondary_source = models.BooleanField(null=True)
    publication_complete = models.BooleanField(null=True)
    payload_sha256 = models.CharField(max_length=64, null=True)
    definition_sha256 = models.CharField(max_length=64, null=True)
    mapping_sha256 = models.CharField(max_length=64, null=True)
    row_semantic_digest = models.BinaryField(null=True)
    historical_visibility_proven = models.BooleanField(null=True)
    supersedes_observation = models.ForeignKey("self", null=True, on_delete=models.PROTECT, related_name="superseding_observations")
    legacy_archive = models.ForeignKey("CollectionEvidenceArchive", null=True, on_delete=models.PROTECT, related_name="legacy_observations")
    run = models.ForeignKey(
        CollectionRun, on_delete=models.PROTECT, related_name="observations"
    )
    scope_run = models.ForeignKey(
        CollectionScopeRun,
        on_delete=models.PROTECT,
        null=True,
        related_name="observations",
    )
    resource_key = models.CharField(max_length=256, null=True)
    product = models.ForeignKey(Product, on_delete=models.SET_NULL, null=True)
    post = models.ForeignKey(
        Post, null=True, blank=True, on_delete=models.PROTECT,
        related_name="collection_observations",
    )
    created_product = models.BooleanField(default=False, db_default=False)
    processing_outcome = models.CharField(max_length=64, null=True)
    updated_at = models.DateTimeField(auto_now=True, null=True)
    mapping = models.ForeignKey(
        SourceSubjectMapping, null=True, on_delete=models.PROTECT
    )
    source_identifier = models.CharField(max_length=256)
    source_subject_kind = models.CharField(max_length=32)
    observed_at = models.DateTimeField(default=timezone.now)
    observation_key = models.CharField(max_length=64)
    status = models.CharField(max_length=16, default="ok")
    published_at = models.DateTimeField(null=True)
    published_date = models.DateField(null=True)
    publication_precision = models.CharField(max_length=16, default="unknown")
    error_code = models.CharField(max_length=64, null=True)

    class Meta:
        db_table = "collection_observations"
        indexes = [
            models.Index(
                fields=["source_identifier", "source_subject_kind", "id"],
                name="idx_obs_native_chart",
                condition=models.Q(
                    mapping__isnull=True,
                    source_subject_kind__in=["model", "repository"],
                ),
            ),
            models.Index(
                fields=["source_identifier", "id"], name="idx_rel_repo_observation",
                condition=models.Q(observation_kind="releases"),
            ),
            models.Index(
                fields=["id"],
                condition=models.Q(legacy_archive__isnull=True),
                name="idx_rg6_obs_unarchived",
            ),
            models.Index(fields=["run", "post"], name="idx_observation_run_post"),
            models.Index(
                fields=["mapping", "observed_at"], name="idx_observation_mapping_time"
            ),
            models.Index(
                fields=["run", "published_date"], name="idx_observation_publication"
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["scope_run", "observation_kind", "receipt_ordinal"],
                name="uq_observation_receipt_ordinal",
            ),
            models.UniqueConstraint(
                fields=["request", "receipt_ordinal"],
                condition=models.Q(request__isnull=False),
                name="uq_observation_request_position",
            ),
            models.CheckConstraint(
                condition=models.Q(observation_kind="x_request_appearance", observation_kind__isnull=False, request__isnull=False)
                | (models.Q(request__isnull=True)
                   & (models.Q(observation_kind__isnull=True) | ~models.Q(observation_kind="x_request_appearance"))),
                name="ck_observation_request_owner",
            ),
            models.CheckConstraint(
                condition=(models.Q(observation_kind="x_page_appearance", source_subject_kind="post_appearance",
                                    scope_run__isnull=False, receipt_ordinal__isnull=False,
                                    source_identifier_is_null__isnull=False, processing_outcome__isnull=False)
                           | models.Q(observation_kind="x_request_appearance", source_subject_kind="post_appearance",
                                      scope_run__isnull=True, receipt_ordinal__isnull=False,
                                      source_identifier_is_null__isnull=False, processing_outcome="received")
                           | (models.Q(observation_kind="x_page_diagnostic", source_subject_kind="aggregate",
                                       scope_run__isnull=False, receipt_ordinal__isnull=False,
                                       source_identifier_is_null__isnull=True))
                           | (models.Q(receipt_ordinal__isnull=True, source_identifier_is_null__isnull=True)
                              & ~models.Q(source_subject_kind="post_appearance")
                              & (models.Q(observation_kind__isnull=True)
                                 | ~models.Q(observation_kind__in=["x_page_appearance", "x_request_appearance", "x_page_diagnostic"])))),
                name="ck_observation_page_receipt",
            ),
            models.CheckConstraint(
                condition=models.Q(source_identifier_is_null__isnull=True)
                | models.Q(source_identifier_is_null=False)
                | models.Q(source_identifier=""),
                name="ck_observation_null_native_id",
            ),
            models.CheckConstraint(
                condition=(models.Q(source_subject_kind="post", post__isnull=False, source_identifier=models.F("post_id"), product__isnull=True, mapping__isnull=True, created_product=False) | (models.Q(post__isnull=True) & ~models.Q(source_subject_kind="post"))),
                name="ck_observation_post_subject",
            ),
            models.UniqueConstraint(
                fields=["scope_run", "resource_key"],
                name="uq_collection_scope_resource",
            ),
            models.UniqueConstraint(
                fields=["run", "observation_key"], name="uq_metric_observation"
            ),
            models.UniqueConstraint(
                fields=["observation_key"],
                condition=models.Q(projection_kind="source-statistics-v1"),
                name="uq_source_statistics_typed",
            ),
            models.CheckConstraint(
                condition=models.Q(observation_key__regex=r"^[0-9a-f]{64}$"),
                name="ck_observation_key",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    source_subject_kind__in=[
                        "model",
                        "repository",
                        "lab",
                        "account",
                        "aggregate",
                        "post",
                        "post_appearance",
                    ]
                ),
                name="ck_observation_kind",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    source_subject_kind__in=["model", "repository", "lab", "account"]
                )
                | models.Q(mapping__isnull=True),
                name="ck_observation_aggregate",
            ),
            models.CheckConstraint(
                condition=models.Q(status="ok", error_code__isnull=True)
                | (
                    models.Q(status="error", error_code__isnull=False)
                    & ~models.Q(error_code="")
                ),
                name="ck_observation_status",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        publication_precision="instant",
                        published_at__isnull=False,
                        published_date__isnull=True,
                    )
                    | models.Q(
                        publication_precision="date",
                        published_at__isnull=True,
                        published_date__isnull=False,
                    )
                    | models.Q(
                        publication_precision="unknown",
                        published_at__isnull=True,
                        published_date__isnull=True,
                    )
                ),
                name="ck_observation_publication",
            ),
        ]


class CollectionObservationMetricSelection(models.Model):
    """A catalog capture selected this exact metric definition before projection."""

    pk = models.CompositePrimaryKey("observation", "source_metric")
    observation = models.ForeignKey(
        CollectionObservation, on_delete=models.PROTECT, related_name="numeric_selections",
    )
    source_metric = models.ForeignKey(SourceMetric, on_delete=models.PROTECT)

    class Meta:
        db_table = "collection_observation_metric_selections"


class MetricValue(models.Model):
    observation = models.ForeignKey(
        CollectionObservation, on_delete=models.PROTECT, related_name="values"
    )
    source_metric = models.ForeignKey(SourceMetric, on_delete=models.PROTECT)
    integer_value = models.DecimalField(max_digits=30, decimal_places=0, null=True)
    float_value = models.FloatField(null=True)
    temporal_status = models.CharField(max_length=16, default="unknown")
    source_timezone_reference = models.ForeignKey(
        TimeZone, db_column="source_timezone_id", null=True, on_delete=models.PROTECT,
        db_index=False,
    )
    as_of_at = models.DateTimeField(null=True)
    as_of_date = models.DateField(null=True)
    window_start_at = models.DateTimeField(
        null=True, db_comment="Inclusive measurement-window start; NULL means unknown, never infinity."
    )
    window_end_at = models.DateTimeField(
        null=True, db_comment="Exclusive measurement-window end; NULL means unknown, never infinity."
    )
    window_range = measurement_window("window_start_at", "window_end_at")
    period_label_date = models.DateField(null=True)
    as_of_basis = models.CharField(max_length=128, null=True)
    window_start_basis = models.CharField(max_length=128, null=True)
    window_end_basis = models.CharField(max_length=128, null=True)
    as_of_unknown_reason = models.CharField(max_length=128, null=True)
    window_start_unknown_reason = models.CharField(max_length=128, null=True)
    window_end_unknown_reason = models.CharField(max_length=128, null=True)
    reported_time_policy = models.CharField(max_length=64, null=True)
    provenance_precision = models.CharField(max_length=32, null=True)

    class Meta:
        db_table = "metric_values"
        indexes = [
            models.Index(
                fields=["source_metric", "observation"], name="idx_value_definition_obs"
            ),
            models.Index(fields=["window_end_at"], name="idx_value_window_end"),
            GistIndex(
                fields=["window_range"],
                condition=models.Q(window_range__isnull=False),
                name="idx_value_window_range",
            ),
            models.Index(fields=["as_of_date"], name="idx_value_as_of_date"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["observation", "source_metric"], name="uq_metric_value"
            ),
            models.CheckConstraint(
                condition=models.Q(
                    integer_value__isnull=False, float_value__isnull=True
                )
                | models.Q(integer_value__isnull=True, float_value__isnull=False),
                name="ck_value_one_number",
            ),
            models.CheckConstraint(
                condition=models.Q(integer_value__isnull=True)
                | models.Q(integer_value__gt=-(10**30), integer_value__lt=10**30),
                name="ck_value_integer_finite",
            ),
            models.CheckConstraint(
                condition=models.Q(float_value__isnull=True)
                | models.Q(float_value__gt=float("-inf"), float_value__lt=float("inf")),
                name="ck_value_float_finite",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    temporal_status__in=["exact", "date_only", "unknown"]
                ),
                name="ck_value_temporal_status",
            ),
            models.CheckConstraint(
                condition=models.Q(as_of_at__isnull=True)
                | models.Q(as_of_date__isnull=True),
                name="ck_value_state_precision",
            ),
            models.CheckConstraint(
                condition=models.Q(window_start_at__isnull=True)
                | models.Q(window_end_at__isnull=True)
                | models.Q(window_end_at__gt=models.F("window_start_at")),
                name="ck_value_window_order",
            ),
            *[
                models.CheckConstraint(
                    condition=models.Q(**{field + "__isnull": True})
                    | models.Q(
                        models.Func(
                            models.F(field),
                            function="isfinite",
                            output_field=models.BooleanField(),
                        )
                    ),
                    name="ck_value_finite_" + field,
                )
                for field in (
                    "as_of_at",
                    "as_of_date",
                    "window_start_at",
                    "window_end_at",
                    "period_label_date",
                )
            ],
        ]


class CollectionCampaign(models.Model):
    """One immutable request/attempt ceiling shared by account jobs."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    campaign_key = models.CharField(max_length=128, unique=True)
    cohort_hash = models.CharField(max_length=64)
    policy_version = models.CharField(max_length=64)
    max_attempts = models.PositiveIntegerField()
    max_requests = models.PositiveIntegerField()
    imported_reserved_requests = models.PositiveBigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "collection_campaigns"
        constraints: ClassVar[list] = [
            models.CheckConstraint(condition=models.Q(max_attempts__gt=0, max_requests__gt=0), name="ck_campaign_positive_limits"),
            models.CheckConstraint(condition=models.Q(cohort_hash__regex=r"^[0-9a-f]{64}$"), name="ck_campaign_cohort_hash"),
            models.CheckConstraint(condition=models.Q(imported_reserved_requests__lte=models.F("max_requests")), name="ck_campaign_imported_reservation_cap"),
        ]


class CollectionJobTarget(models.Model):
    """One frozen selected identity, or an explicitly unresolved selection."""

    job = models.ForeignKey(CollectionJob, on_delete=models.PROTECT, related_name="targets")
    target_key = models.CharField(max_length=256)
    ordinal = models.PositiveIntegerField()
    subject = models.ForeignKey(MeasurementSubject, null=True, on_delete=models.PROTECT)
    mapping = models.ForeignKey(SourceSubjectMapping, null=True, on_delete=models.PROTECT)
    native_identifier = models.TextField(null=True)
    target_kind = models.CharField(max_length=32)
    target_role = models.CharField(max_length=32)
    resolution_state = models.CharField(max_length=16)
    gap_reason = models.CharField(max_length=64, default="")
    evidence_observation = models.ForeignKey(CollectionObservation, null=True, on_delete=models.PROTECT)
    parent_target = models.ForeignKey("self", null=True, on_delete=models.PROTECT, related_name="child_targets")
    search_query = models.ForeignKey(SearchQuery, null=True, on_delete=models.PROTECT)
    requested_start_at = models.DateTimeField(null=True)
    requested_end_at = models.DateTimeField(null=True)
    membership_source = models.CharField(max_length=64, null=True)
    membership_run_reference = models.TextField(null=True)
    last_reconciled_at = models.DateTimeField(null=True)
    selection_basis = models.CharField(max_length=64, null=True)
    selection_sha256 = models.CharField(max_length=64, null=True)
    identifier_scope = models.ForeignKey(SourceIdentifierNamespace, null=True, on_delete=models.PROTECT)
    source_row_index = models.PositiveIntegerField(null=True)
    review_confirmed = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def identifier_scope_code(self):
        return self.identifier_scope.code if self.identifier_scope_id else None

    class Meta:
        db_table = "collection_job_targets"
        constraints: ClassVar[list] = [
            models.UniqueConstraint(fields=["job", "target_key"], name="uq_collection_target_key"),
            models.CheckConstraint(condition=models.Q(requested_start_at__isnull=True) | models.Q(requested_end_at__isnull=True) | models.Q(requested_end_at__gt=models.F("requested_start_at")), name="ck_collection_target_bounds"),
            models.UniqueConstraint(fields=["job", "ordinal"], name="uq_collection_target_ordinal"),
            models.CheckConstraint(condition=(models.Q(resolution_state="resolved", subject__isnull=False, search_query__isnull=True, gap_reason="") | models.Q(resolution_state="resolved", subject__isnull=True, search_query__isnull=False, target_kind="query", gap_reason="") | (models.Q(resolution_state="unresolved", subject__isnull=True, search_query__isnull=True, mapping__isnull=True) & ~models.Q(gap_reason=""))), name="ck_collection_target_resolution"),
        ]


class CollectionAttempt(models.Model):
    """One execution/reservation of a logical collection, including a resumption."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    run = models.ForeignKey(CollectionRun, on_delete=models.PROTECT, related_name="attempts")
    attempt_key = models.CharField(max_length=64, unique=True)
    source_invocation_id = models.TextField(null=True)
    ordinal = models.PositiveIntegerField()
    lease_token = models.UUIDField(null=True)
    lease_expires_at = models.DateTimeField(null=True)
    started_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)
    outcome = models.CharField(max_length=24, default="pending")
    stop_reason = models.CharField(max_length=64, null=True)
    credential_purpose = models.CharField(max_length=32, null=True)
    reserved_requests = models.PositiveIntegerField(null=True)
    reserved_bytes = models.PositiveBigIntegerField(null=True)
    response_byte_limit = models.PositiveBigIntegerField(null=True)
    effective_seconds = models.PositiveIntegerField(null=True)
    effective_items = models.PositiveIntegerField(null=True)
    retry_count = models.PositiveIntegerField(default=0)
    actual_requests = models.PositiveIntegerField(default=0)
    actual_response_bytes = models.PositiveBigIntegerField(default=0)
    actual_items = models.PositiveIntegerField(default=0)
    unknown_sent_requests = models.PositiveIntegerField(default=0)
    accounting_complete = models.BooleanField(default=False)
    imported_at = models.DateTimeField(null=True)

    class Meta:
        db_table = "collection_attempts"
        constraints: ClassVar[list] = [
            models.UniqueConstraint(fields=["run", "ordinal"], name="uq_collection_attempt_ordinal"),
            models.UniqueConstraint(fields=["run"], condition=models.Q(outcome="running"), name="uq_collection_live_attempt"),
            models.CheckConstraint(condition=models.Q(ordinal__gt=0), name="ck_collection_attempt_ordinal"),
            models.CheckConstraint(condition=models.Q(started_at__isnull=True) | models.Q(finished_at__isnull=True) | models.Q(finished_at__gte=models.F("started_at")), name="ck_collection_attempt_clocks"),
        ]


class CollectionEvidenceArchive(models.Model):
    """One immutable captured document; clocks and identity stay on its owners."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    content_sha256 = models.CharField(max_length=64)
    encoding = models.CharField(max_length=32)
    media_type = models.CharField(max_length=128)
    byte_count = models.PositiveBigIntegerField()
    body = models.BinaryField()
    capture_kind = models.CharField(max_length=32)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "collection_evidence_archives"
        constraints: ClassVar[list] = [
            models.UniqueConstraint(fields=["content_sha256", "encoding"], name="uq_collection_archive_content"),
            models.CheckConstraint(condition=models.Q(content_sha256__regex=r"^[0-9a-f]{64}$"), name="ck_collection_archive_hash"),
        ]


HTTP_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
HTTP_METHOD_CHOICES = tuple((method, method) for method in HTTP_METHODS)


class CollectionRequest(models.Model):
    """One transport attempt, kept even if it returns no body."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    attempt = models.ForeignKey(CollectionAttempt, on_delete=models.PROTECT, related_name="requests")
    scope_run = models.ForeignKey(CollectionScopeRun, on_delete=models.PROTECT, related_name="requests")
    provider_source = models.ForeignKey(
        DataSource, on_delete=models.PROTECT, null=True, db_index=False,
        related_name="provider_requests",
    )
    credential_purpose = models.CharField(max_length=16, null=True)
    returned_count = models.PositiveIntegerField(null=True)
    ordinal = models.PositiveIntegerField()
    reserved_usd = models.DecimalField(max_digits=12, decimal_places=6, null=True)
    estimated_usd = models.DecimalField(max_digits=12, decimal_places=6, null=True)
    receipt_kind = models.CharField(max_length=24, default="physical")
    http_method = models.CharField(max_length=8, choices=HTTP_METHOD_CHOICES, null=True)
    endpoint_url = models.TextField(null=True)
    requested_start_at = models.DateTimeField(null=True)
    requested_end_at = models.DateTimeField(null=True)
    requested_start_date = models.DateField(null=True)
    requested_end_date = models.DateField(null=True)
    request_revision = models.TextField(null=True)
    request_group = models.CharField(max_length=64, null=True)
    request_config = models.CharField(max_length=128, null=True)
    request_category = models.CharField(max_length=128, null=True)
    cursor_before = models.TextField(null=True)
    cursor_after = models.TextField(null=True)
    started_at = models.DateTimeField(null=True)
    received_at = models.DateTimeField(null=True)
    transport_outcome = models.CharField(max_length=32, default="pending")
    http_status = models.PositiveSmallIntegerField(null=True)
    error_code = models.CharField(max_length=64, null=True)
    retry_after_at = models.DateTimeField(null=True)
    response_bytes = models.PositiveBigIntegerField(null=True)
    etag = models.TextField(null=True)
    response_etag = models.TextField(null=True)
    archive = models.ForeignKey(CollectionEvidenceArchive, null=True, on_delete=models.PROTECT, related_name="requests")
    accounting_complete = models.BooleanField(default=False)
    raw_count = models.PositiveBigIntegerField(null=True)
    response_sha256 = models.BinaryField(null=True)
    body_lost = models.BooleanField(null=True)
    selection_accounted = models.BooleanField(null=True)

    class Meta:
        db_table = "collection_requests"
        constraints: ClassVar[list] = [
            models.CheckConstraint(condition=models.Q(reserved_usd__isnull=True)
                | models.Q(reserved_usd__gte=0), name="ck_collection_request_reserve"),
            models.CheckConstraint(condition=models.Q(estimated_usd__isnull=True)
                | models.Q(estimated_usd__gte=0), name="ck_collection_request_estimate"),
            models.CheckConstraint(
                condition=models.Q(response_sha256__isnull=True) | models.Q(Exact(
                    models.Func(models.F("response_sha256"), function="octet_length", output_field=models.IntegerField()),
                    models.Value(32),
                )),
                name="ck_request_response_sha256",
            ),
            models.CheckConstraint(
                condition=models.Q(raw_count__isnull=True, response_sha256__isnull=True,
                                   body_lost__isnull=True, selection_accounted__isnull=True)
                | (models.Q(body_lost__isnull=False, selection_accounted__isnull=False)
                   & (models.Q(raw_count__isnull=True, response_sha256__isnull=True, body_lost=False, selection_accounted=False)
                      | models.Q(raw_count__isnull=False, response_sha256__isnull=False,
                                 response_bytes__isnull=False, transport_outcome="received"))),
                name="ck_request_staging_receipt",
            ),
            models.UniqueConstraint(fields=["attempt", "ordinal"], name="uq_collection_request_ordinal"),
            models.CheckConstraint(condition=models.Q(ordinal__gt=0), name="ck_collection_request_ordinal"),
            models.CheckConstraint(condition=models.Q(http_status__isnull=True) | models.Q(http_status__gte=100, http_status__lte=599), name="ck_collection_request_status"),
            models.CheckConstraint(condition=models.Q(receipt_kind__in=["physical", "legacy_receipt"]), name="ck_collection_request_kind"),
            models.CheckConstraint(condition=models.Q(http_method__isnull=True) | models.Q(http_method__in=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]), name="ck_collection_request_http_method"),
        ]


class CollectionScopeRequestUse(models.Model):
    """An ordered use of a captured reply by a scope, including later runs."""

    pk = models.CompositePrimaryKey("scope_run", "request")
    scope_run = models.ForeignKey(
        CollectionScopeRun, on_delete=models.PROTECT,
        related_name="request_uses",
    )
    request = models.ForeignKey(
        CollectionRequest, on_delete=models.PROTECT,
        related_name="scope_uses",
    )
    ordinal = models.PositiveIntegerField()
    observed_at = models.DateTimeField()

    class Meta:
        db_table = "collection_scope_request_uses"
        constraints = [
            models.UniqueConstraint(
                fields=["scope_run", "ordinal"], name="uq_scope_request_use_order"
            ),
        ]


class CollectionScopeCursorReceipt(models.Model):
    """One ordered cursor checkpoint; it does not establish an HTTP request."""

    pk = models.CompositePrimaryKey("scope_run", "position")
    scope_run = models.ForeignKey(
        CollectionScopeRun, on_delete=models.CASCADE, related_name="cursor_receipts",
    )
    position = models.PositiveIntegerField()
    cursor = models.TextField()

    class Meta:
        db_table = "collection_scope_cursor_receipts"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(position__gt=0), name="ck_scope_cursor_position",
            ),
        ]


class CollectionObservationInput(models.Model):
    """One request receipt or preceding resource result used by an observation."""

    observation = models.ForeignKey(CollectionObservation, on_delete=models.PROTECT, related_name="inputs")
    input_request = models.ForeignKey(CollectionRequest, null=True, on_delete=models.PROTECT)
    input_observation = models.ForeignKey(CollectionObservation, null=True, on_delete=models.PROTECT, related_name="derived_inputs")
    input_role = models.CharField(max_length=32)
    row_locator = models.TextField(null=True)
    input_sha256 = models.CharField(max_length=64, null=True)

    class Meta:
        db_table = "collection_observation_inputs"
        constraints: ClassVar[list] = [
            models.CheckConstraint(condition=models.Q(input_request__isnull=False, input_observation__isnull=True) | models.Q(input_request__isnull=True, input_observation__isnull=False), name="ck_collection_input_one_owner"),
            models.CheckConstraint(condition=~models.Q(observation=models.F("input_observation")), name="ck_collection_input_not_self"),
            models.UniqueConstraint(fields=["observation", "input_request", "input_role"], condition=models.Q(input_request__isnull=False), name="uq_collection_input_request"),
            models.UniqueConstraint(fields=["observation", "input_observation", "input_role"], condition=models.Q(input_observation__isnull=False), name="uq_collection_input_observation"),
        ]


class CollectionResourceSnapshot(models.Model):
    """Historical nonnumeric facts for one repository/account/asset result."""

    observation = models.OneToOneField(CollectionObservation, primary_key=True, on_delete=models.PROTECT, related_name="resource_snapshot")
    resource_kind = models.CharField(max_length=32)
    native_identifier = models.TextField()
    native_stable_id = models.TextField(null=True)
    display_name = models.TextField(null=True)
    publisher_account = models.ForeignKey(Account, null=True, on_delete=models.PROTECT)
    provider_created_at = models.DateTimeField(null=True)
    provider_created_date = models.DateField(null=True)
    provider_created_precision = models.CharField(max_length=16, default="unknown")
    provider_created_unknown_reason = models.CharField(max_length=64, null=True)
    provider_modified_at = models.DateTimeField(null=True)
    provider_modified_date = models.DateField(null=True)
    provider_modified_precision = models.CharField(max_length=16, default="unknown")
    provider_modified_unknown_reason = models.CharField(max_length=64, null=True)
    authored_at = models.DateTimeField(null=True)
    committed_at = models.DateTimeField(null=True)
    revision = models.TextField(null=True)
    tree_revision = models.TextField(null=True)
    content_hash = models.TextField(null=True)
    hash_algorithm = models.CharField(max_length=16, null=True)
    is_private = models.BooleanField(null=True)
    gating_state = models.ForeignKey(ModelGatingState, null=True, on_delete=models.PROTECT)
    is_disabled = models.BooleanField(null=True)
    pipeline_tag = models.ForeignKey(ModelTask, null=True, on_delete=models.PROTECT)
    library_name = models.ForeignKey(SoftwareLibrary, null=True, on_delete=models.PROTECT)
    file_change_kind = models.CharField(max_length=32, null=True)
    file_comparison_basis = models.CharField(max_length=64, null=True)
    prior_snapshot = models.ForeignKey("self", null=True, on_delete=models.PROTECT)

    class Meta:
        db_table = "collection_resource_snapshots"
        indexes: ClassVar[list] = [
            models.Index(fields=["native_stable_id"], name="idx_release_native_id",
                         condition=models.Q(resource_kind="releases")),
        ]
        constraints: ClassVar[list] = [
            models.CheckConstraint(condition=models.Q(provider_created_precision="unknown", provider_created_at__isnull=True, provider_created_date__isnull=True) | models.Q(provider_created_precision="instant", provider_created_at__isnull=False, provider_created_date__isnull=True) | models.Q(provider_created_precision="date", provider_created_at__isnull=True, provider_created_date__isnull=False), name="ck_resource_created_precision"),
            models.CheckConstraint(condition=models.Q(provider_modified_precision="unknown", provider_modified_at__isnull=True, provider_modified_date__isnull=True) | models.Q(provider_modified_precision="instant", provider_modified_at__isnull=False, provider_modified_date__isnull=True) | models.Q(provider_modified_precision="date", provider_modified_at__isnull=True, provider_modified_date__isnull=False), name="ck_resource_modified_precision"),
        ]


class CollectionMetricGap(models.Model):
    """One selected missing counter, distinguished from a real numeric zero."""

    observation = models.ForeignKey(CollectionObservation, on_delete=models.PROTECT, related_name="metric_gaps")
    source_metric = models.ForeignKey(SourceMetric, on_delete=models.PROTECT)
    reason_code = models.CharField(max_length=64)
    recoverable = models.BooleanField()
    first_confirmed_at = models.DateTimeField(null=True)
    last_confirmed_at = models.DateTimeField(null=True)
    evidence_request = models.ForeignKey(CollectionRequest, null=True, on_delete=models.PROTECT)

    class Meta:
        db_table = "collection_metric_gaps"
        constraints: ClassVar[list] = [
            models.UniqueConstraint(fields=["observation", "source_metric"], name="uq_collection_metric_gap"),
            models.CheckConstraint(condition=~models.Q(reason_code=""), name="ck_collection_gap_reason"),
        ]


class CollectionCorrection(models.Model):
    """One immutable, readable before/after attribution or timing correction."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    observation = models.ForeignKey(CollectionObservation, on_delete=models.PROTECT, related_name="corrections")
    metric_value = models.ForeignKey(MetricValue, null=True, on_delete=models.PROTECT, related_name="corrections")
    predecessor = models.ForeignKey("self", null=True, on_delete=models.PROTECT)
    correction_kind = models.CharField(max_length=24)
    policy_version = models.CharField(max_length=64)
    actor = models.ForeignKey(Actor, on_delete=models.PROTECT)
    reason_code = models.CharField(max_length=64)
    recorded_at = models.DateTimeField(null=True)
    recorded_at_precision = models.CharField(max_length=16, default="unknown")
    imported_at = models.DateTimeField(null=True)
    before_product = models.ForeignKey(Product, null=True, on_delete=models.PROTECT, related_name="corrections_before")
    after_product = models.ForeignKey(Product, null=True, on_delete=models.PROTECT, related_name="corrections_after")
    before_mapping = models.ForeignKey(SourceSubjectMapping, null=True, on_delete=models.PROTECT, related_name="corrections_before")
    after_mapping = models.ForeignKey(SourceSubjectMapping, null=True, on_delete=models.PROTECT, related_name="corrections_after")
    before_temporal_status = models.CharField(max_length=16, null=True)
    after_temporal_status = models.CharField(max_length=16, null=True)
    before_source_timezone_reference = models.ForeignKey(
        TimeZone, db_column="before_source_timezone_id", null=True,
        on_delete=models.PROTECT, related_name="corrections_before", db_index=False,
    )
    after_source_timezone_reference = models.ForeignKey(
        TimeZone, db_column="after_source_timezone_id", null=True,
        on_delete=models.PROTECT, related_name="corrections_after", db_index=False,
    )
    before_as_of_at = models.DateTimeField(null=True)
    after_as_of_at = models.DateTimeField(null=True)
    before_as_of_date = models.DateField(null=True)
    after_as_of_date = models.DateField(null=True)
    before_window_start_at = models.DateTimeField(null=True)
    after_window_start_at = models.DateTimeField(null=True)
    before_window_end_at = models.DateTimeField(null=True)
    after_window_end_at = models.DateTimeField(null=True)
    before_period_label_date = models.DateField(null=True)
    after_period_label_date = models.DateField(null=True)
    before_as_of_basis = models.CharField(max_length=128, null=True)
    after_as_of_basis = models.CharField(max_length=128, null=True)
    before_window_start_basis = models.CharField(max_length=128, null=True)
    after_window_start_basis = models.CharField(max_length=128, null=True)
    before_window_end_basis = models.CharField(max_length=128, null=True)
    after_window_end_basis = models.CharField(max_length=128, null=True)
    before_as_of_unknown_reason = models.CharField(max_length=128, null=True)
    after_as_of_unknown_reason = models.CharField(max_length=128, null=True)
    before_window_start_unknown_reason = models.CharField(max_length=128, null=True)
    after_window_start_unknown_reason = models.CharField(max_length=128, null=True)
    before_window_end_unknown_reason = models.CharField(max_length=128, null=True)
    after_window_end_unknown_reason = models.CharField(max_length=128, null=True)
    before_reported_time_policy = models.CharField(max_length=64, null=True)
    after_reported_time_policy = models.CharField(max_length=64, null=True)
    before_provenance_precision = models.CharField(max_length=32, null=True)
    after_provenance_precision = models.CharField(max_length=32, null=True)

    class Meta:
        db_table = "collection_corrections"
        indexes: ClassVar[list] = [models.Index(fields=["observation", "recorded_at"], name="idx_collection_correction_time")]
        constraints: ClassVar[list] = [
            models.UniqueConstraint(fields=["predecessor"], condition=models.Q(predecessor__isnull=False), name="uq_collection_correction_child"),
            models.UniqueConstraint(fields=["metric_value"], condition=models.Q(correction_kind="timing", predecessor__isnull=True), name="uq_collection_timing_root"),
            models.UniqueConstraint(fields=["observation"], condition=models.Q(correction_kind="attribution", predecessor__isnull=True), name="uq_collection_attribution_root"),
            models.CheckConstraint(condition=models.Q(correction_kind="timing", metric_value__isnull=False) | models.Q(correction_kind="attribution", metric_value__isnull=True), name="ck_collection_correction_kind"),
            models.CheckConstraint(condition=models.Q(recorded_at_precision="unknown", recorded_at__isnull=True) | models.Q(recorded_at_precision="instant", recorded_at__isnull=False), name="ck_collection_correction_clock"),
        ]


class EditorialAssessment(models.Model):
    """One bounded evaluation of all tracks at a fixed quarter-hour cutoff."""

    interval = models.DateTimeField()
    scope = models.CharField(max_length=80, default="editorial")
    cutoff = models.DateTimeField()
    source_cycle_id = models.TextField()
    state = models.CharField(max_length=24, default="running")
    fence = models.PositiveIntegerField(default=1)
    lease_until = models.DateTimeField()
    packet = models.JSONField(default=dict)
    decisions = models.JSONField(default=dict)
    outcome = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "editorial_assessments"
        constraints: ClassVar[list] = [
            models.UniqueConstraint(
                fields=["scope", "interval"], name="uq_editorial_scope_interval"
            )
        ]
        indexes: ClassVar[list] = [
            models.Index(
                fields=["state", "interval"], name="idx_editorial_assessment_state"
            )
        ]


class EditorialBudget(models.Model):
    day = models.DateField(primary_key=True)
    reserved_usd = models.DecimalField(max_digits=12, decimal_places=6, default=0)
    calls = models.PositiveIntegerField(default=0)
    media_calls = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "editorial_budgets"
        constraints: ClassVar[list] = [
            models.CheckConstraint(
                condition=models.Q(reserved_usd__gte=0),
                name="ck_editorial_budget_positive",
            )
        ]


class EditorialCall(models.Model):
    assessment = models.ForeignKey(
        EditorialAssessment, on_delete=models.PROTECT, related_name="calls"
    )
    stage = models.CharField(max_length=200)
    kind = models.CharField(max_length=16)
    state = models.CharField(max_length=24, default="sent")
    reserved_usd = models.DecimalField(max_digits=12, decimal_places=6)
    budget_day = models.DateField()
    response = models.JSONField(default=dict)
    error_code = models.CharField(max_length=80, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "editorial_calls"
        constraints: ClassVar[list] = [
            models.UniqueConstraint(
                fields=["assessment", "stage"], name="uq_editorial_call_stage"
            ),
            models.UniqueConstraint(
                fields=["stage"],
                condition=models.Q(kind="media"),
                name="uq_editorial_media_stage",
            ),
        ]
        indexes: ClassVar[list] = [
            models.Index(
                fields=["state", "created_at"], name="idx_editorial_call_state"
            )
        ]


class EditorialStory(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    development_key = models.CharField(max_length=160, unique=True)
    anchor_ids = models.JSONField(default=list)
    event_dossier = models.OneToOneField("EventDossier", null=True, blank=True,
        on_delete=models.PROTECT, related_name="editorial_development")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "editorial_stories"
        indexes: ClassVar[list] = [GinIndex(fields=["anchor_ids"], name="idx_editorial_story_anchors")]


class EditorialEdition(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    story = models.ForeignKey(
        EditorialStory, on_delete=models.PROTECT, related_name="editions"
    )
    assessment = models.ForeignKey(
        EditorialAssessment, on_delete=models.PROTECT, related_name="editions"
    )
    track = models.CharField(max_length=16)
    locale = models.CharField(max_length=12)
    revision = models.PositiveIntegerField()
    headline = models.CharField(max_length=160)
    byline = models.CharField(max_length=500)
    article = models.TextField()
    importance = models.FloatField()
    occurred_at = models.DateTimeField()
    fingerprint = models.CharField(max_length=64)
    voice = models.JSONField(default=dict)
    model = models.CharField(max_length=160)
    evidence = models.JSONField(default=dict)
    selection = models.JSONField(default=dict)
    published_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "editorial_editions"
        constraints: ClassVar[list] = [
            models.UniqueConstraint(
                fields=["story", "track", "locale", "revision"],
                name="uq_editorial_edition_revision",
            ),
            models.UniqueConstraint(
                fields=["story", "track", "locale", "fingerprint"],
                name="uq_editorial_edition_evidence",
            ),
            models.UniqueConstraint(
                fields=["assessment", "locale"],
                condition=models.Q(track="chatter"),
                name="uq_editorial_chatter_interval",
            ),
            models.CheckConstraint(
                condition=models.Q(track__in=["chatter", "pulse"]),
                name="ck_editorial_edition_track",
            ),
            models.CheckConstraint(
                condition=models.Q(importance__gte=0, importance__lte=100),
                name="ck_editorial_importance",
            ),
        ]
        indexes: ClassVar[list] = [
            models.Index(
                fields=["track", "locale", "-published_at", "-id"],
                name="idx_editorial_feed",
            )
        ]


class EditorialHero(models.Model):
    key = models.CharField(primary_key=True, max_length=40)
    edition = models.ForeignKey(EditorialEdition, on_delete=models.PROTECT, null=True)

    class Meta:
        db_table = "editorial_heroes"


class ContentPicture(models.Model):
    """Optional generic attachment; source assets never become generated originals."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    content_kind = models.CharField(max_length=24)
    content_id = models.CharField(max_length=160)
    source_platform = models.CharField(max_length=24, default="x")
    revision_hash = models.CharField(max_length=64)
    text = models.ForeignKey(OriginalContentText, on_delete=models.PROTECT, null=True, blank=True, related_name="pictures")
    run = models.ForeignKey(OriginalContentRun, on_delete=models.PROTECT, null=True, blank=True, related_name="pictures")
    assessment = models.ForeignKey(
        EditorialAssessment, on_delete=models.PROTECT, null=True
    )
    person_media = models.ForeignKey(PersonMedia, on_delete=models.PROTECT, null=True)
    source_media = models.ForeignKey(
        StaffMediaObject, on_delete=models.PROTECT, null=True
    )
    provenance = models.JSONField(default=dict)
    treatment = models.TextField(blank=True, default="")
    mode = models.CharField(max_length=16)
    state = models.CharField(max_length=24, default="selected")
    provider_task_id = models.CharField(max_length=160, blank=True, default="")
    poll_count = models.PositiveIntegerField(default=0)
    next_poll_at = models.DateTimeField(null=True)
    poll_lease_until = models.DateTimeField(null=True)
    generated_storage_name = models.TextField(blank=True, default="")
    generated_sha256 = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "content_pictures"
        constraints: ClassVar[list] = [
            models.UniqueConstraint(
                fields=["content_kind", "content_id", "revision_hash"],
                name="uq_editorial_picture_revision",
            )
        ]
        indexes: ClassVar[list] = [
            models.Index(
                fields=["state", "next_poll_at"], name="idx_editorial_picture_poll"
            )
        ]


EditorialPicture = ContentPicture


# Additive official model-lab discovery. Account FKs must join the benchmark
# branch's provider-neutral account migration inventory before that cutover.
class OfficialCompanyScan(models.Model):
    key = models.CharField(max_length=64, primary_key=True)
    started_at = models.DateTimeField(default=timezone.now)
    cursor = models.TextField(blank=True, default="")
    population = models.PositiveIntegerField(default=0)
    enumerated = models.PositiveIntegerField(default=0)
    complete = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "official_company_scans"


class OfficialCompanyAccountState(models.Model):
    native_account_id = models.TextField(db_column="account_id", null=True, editable=False)
    account = models.OneToOneField(
        Account, db_column="account_key", on_delete=models.PROTECT, related_name="official_company_state"
    )
    evidence_hash = models.CharField(max_length=64)
    evidence = models.JSONField(default=dict)
    status = models.CharField(max_length=24, default="pending")
    decision = models.JSONField(default=dict)
    model = models.CharField(max_length=128, blank=True, default="")
    policy_version = models.CharField(max_length=96, blank=True, default="")
    candidate_priority = models.PositiveSmallIntegerField(null=True, blank=True)
    candidate_policy_version = models.CharField(max_length=96, blank=True, default="")
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    claim_token = models.CharField(max_length=64, blank=True, default="")
    claim_expires_at = models.DateTimeField(null=True, blank=True)
    initial_scan = models.ForeignKey(
        OfficialCompanyScan, on_delete=models.PROTECT, null=True, blank=True
    )
    registered_brand = models.ForeignKey(
        Brand, on_delete=models.PROTECT, null=True, blank=True
    )
    registered_company = models.ForeignKey(
        Company, on_delete=models.PROTECT, null=True, blank=True
    )
    last_error = models.CharField(max_length=128, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        fields = kwargs.get("update_fields")
        if fields is None or "account" in fields or "account_id" in fields:
            self.native_account_id = self.account.author_id
            if fields is not None:
                kwargs["update_fields"] = set(fields) | {"native_account_id"}
        return super().save(*args, **kwargs)

    class Meta:
        db_table = "official_company_account_states"
        indexes: ClassVar[list[models.Index]] = [
            models.Index(
                fields=["status", "next_attempt_at"], name="idx_official_co_due"
            ),
            models.Index(fields=["status", "candidate_priority"], name="idx_official_co_priority")
        ]
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(
                condition=models.Q(
                    status__in=[
                        "pending",
                        "claimed",
                        "accepted",
                        "rejected",
                        "review_needed",
                        "retry_due",
                        "registered",
                        "no_evidence",
                        "deferred",
                        "suppressed",
                    ]
                ),
                name="ck_official_co_status",
            )
        ]


class OfficialCompanyBudget(models.Model):
    key = models.CharField(max_length=96, primary_key=True)
    reserved_usd = models.DecimalField(max_digits=16, decimal_places=10, default=0)
    spent_usd = models.DecimalField(max_digits=16, decimal_places=10, default=0)

    class Meta:
        db_table = "official_company_budgets"
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(
                condition=models.Q(reserved_usd__gte=0, spent_usd__gte=0),
                name="ck_official_co_funding",
            )
        ]


class OfficialCompanyAttempt(models.Model):
    state = models.ForeignKey(
        OfficialCompanyAccountState,
        on_delete=models.PROTECT,
        related_name="attempt_records",
    )
    evidence_hash = models.CharField(max_length=64)
    evidence = models.JSONField(default=dict)
    claim_token = models.CharField(max_length=64, unique=True)
    model = models.CharField(max_length=128)
    policy_version = models.CharField(max_length=96)
    status = models.CharField(max_length=24, default="reserved")
    decision = models.JSONField(default=dict)
    reserved_usd = models.DecimalField(max_digits=16, decimal_places=10)
    actual_usd = models.DecimalField(max_digits=16, decimal_places=10, null=True)
    budget_keys = models.JSONField(default=list)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    error_code = models.CharField(max_length=128, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True)

    class Meta:
        db_table = "official_company_attempts"
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(
                condition=models.Q(reserved_usd__gte=0)
                & (models.Q(actual_usd__isnull=True) | models.Q(actual_usd__gte=0)),
                name="ck_official_co_attempt_cost",
            )
        ]


class OfficialCompanyListIntent(models.Model):
    native_account_id = models.TextField(db_column="account_id", null=True, editable=False)
    account = models.ForeignKey(
        Account, db_column="account_key", on_delete=models.PROTECT, related_name="official_list_intents"
    )
    state = models.ForeignKey(
        OfficialCompanyAccountState,
        on_delete=models.PROTECT,
        related_name="list_intents",
    )
    evidence_hash = models.CharField(max_length=64)
    list_id = models.BigIntegerField()
    status = models.CharField(max_length=24, default="pending")
    claim_token = models.CharField(max_length=64, blank=True, default="")
    claim_expires_at = models.DateTimeField(null=True)
    next_attempt_at = models.DateTimeField(null=True)
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.CharField(max_length=128, blank=True, default="")
    confirmed_at = models.DateTimeField(null=True)
    add_requested_at = models.DateTimeField(null=True, blank=True)
    add_acknowledged_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        fields = kwargs.get("update_fields")
        if fields is None or "account" in fields or "account_id" in fields:
            self.native_account_id = self.account.author_id
            if fields is not None:
                kwargs["update_fields"] = set(fields) | {"native_account_id"}
        return super().save(*args, **kwargs)

    class Meta:
        db_table = "official_company_list_intents"
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(
                fields=["list_id", "account"], name="uq_official_co_list_intent"
            ),
            models.CheckConstraint(
                condition=models.Q(
                    status__in=[
                        "pending",
                        "claimed",
                        "retry_due",
                        "verify_needed",
                        "blocked_auth",
                        "confirmed",
                        "review_needed",
                        "suppressed",
                    ]
                ),
                name="ck_official_co_list_status",
            ),
        ]
        indexes: ClassVar[list[models.Index]] = [
            models.Index(
                fields=["status", "next_attempt_at"], name="idx_official_co_list_due"
            )
        ]


class OfficialCompanyOwnerCredential(models.Model):
    """Opaque encrypted owner tokens; encryption key stays in managed secrets."""

    key = models.CharField(max_length=64, primary_key=True)
    encrypted_tokens = models.BinaryField()
    status = models.CharField(max_length=24, default="ready")
    revision = models.PositiveIntegerField(default=1)
    blocked_reason = models.CharField(max_length=128, blank=True, default="", db_default="")
    blocked_origin = models.CharField(
        max_length=24, blank=True, default="", db_default="",
        choices=[(value, value) for value in (
            "provider", "refresh", "local_configuration", "operator", "legacy_unknown",
        )],
    )
    blocked_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "official_company_owner_credentials"
        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(
                condition=models.Q(status__in=["ready", "refreshing", "blocked"]),
                name="ck_official_co_credential",
            ),
            models.CheckConstraint(
                condition=models.Q(blocked_origin__in=[
                    "", "provider", "refresh", "local_configuration", "operator", "legacy_unknown",
                ]),
                name="ck_official_co_block_origin",
            ),
        ]


class OfficialCompanyProviderState(models.Model):
    key = models.CharField(max_length=64, primary_key=True)
    credential_revision = models.CharField(max_length=64)
    blocked_reason = models.CharField(max_length=96, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "official_company_provider_states"


# Render's deployed benchmark launcher imports these names. They point to the
# canonical models and add no tables or duplicate model registration.
MetricCollectionRun = CollectionRun
MetricObservation = CollectionObservation


# Event Dossier research foundation. Collection and measurement storage stay shared.
class EventDossierIntakeDecision(models.Model):
    """An evidenced disposition, including when a candidate has no product name."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    event_dossier = models.ForeignKey(
        "EventDossier", on_delete=models.PROTECT, related_name="intake_decisions"
    )
    supporting_claim = models.ForeignKey(
        "EventDossierClaim", on_delete=models.PROTECT, related_name="intake_decisions"
    )
    recorded_at = models.DateTimeField(default=timezone.now)
    outcome = models.CharField(max_length=16)
    actor = models.TextField()
    method_version = models.TextField()
    reason = models.TextField()
    input_hash = models.CharField(max_length=64)

    class Meta:
        db_table = "event_dossier_intake_decisions"
        constraints = [
            models.UniqueConstraint(
                fields=["event_dossier", "input_hash"], name="uq_ed_intake_input"
            ),
            models.CheckConstraint(
                condition=models.Q(
                    outcome__in=["pending", "non_release", "scam", "superseded"]
                ),
                name="ck_ed_intake_outcome",
            ),
            models.CheckConstraint(
                condition=models.Q(input_hash__regex=r"^[0-9a-f]{64}$"),
                name="ck_ed_intake_hash",
            ),
            models.CheckConstraint(
                condition=~models.Q(actor="")
                & ~models.Q(method_version="")
                & ~models.Q(reason=""),
                name="ck_ed_intake_text",
            ),
        ]
        indexes = [
            models.Index(
                fields=["event_dossier", "-recorded_at"], name="idx_ed_intake_latest"
            )
        ]


class DiscussionWindowSnapshot(models.Model):
    """A reusable calculation over stored discussion; not a provider observation."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    subject = models.ForeignKey(
        MeasurementSubject, on_delete=models.PROTECT, related_name="discussion_windows"
    )
    window_start = models.DateTimeField()
    window_end = models.DateTimeField()
    observed_at = models.DateTimeField(default=timezone.now)
    knowledge_cutoff_at = models.DateTimeField()
    method_version = models.CharField(max_length=64)
    history_policy = models.CharField(max_length=24)
    input_hash = models.CharField(max_length=64)
    post_count = models.PositiveIntegerField()
    account_count = models.PositiveIntegerField()
    count_rows = models.PositiveIntegerField()
    coverage = models.CharField(max_length=24, default="stored_only")
    coverage_note = models.TextField()

    class Meta:
        db_table = "discussion_window_snapshots"
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "subject",
                    "window_start",
                    "window_end",
                    "method_version",
                    "history_policy",
                    "input_hash",
                ],
                name="uq_discussion_window_input",
            ),
            models.CheckConstraint(
                condition=models.Q(window_end__gt=models.F("window_start")),
                name="ck_discussion_window_order",
            ),
            models.CheckConstraint(
                condition=models.Q(account_count__lte=models.F("post_count")),
                name="ck_discussion_accounts",
            ),
            models.CheckConstraint(
                condition=models.Q(knowledge_cutoff_at__lte=models.F("observed_at")),
                name="ck_discussion_cutoff",
            ),
            models.CheckConstraint(
                condition=models.Q(input_hash__regex=r"^[0-9a-f]{64}$"),
                name="ck_discussion_hash",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    history_policy__in=["current_definition", "historical_inclusive"]
                ),
                name="ck_discussion_policy",
            ),
            models.CheckConstraint(
                condition=models.Q(coverage__in=["stored_only", "no_stored_posts"])
                & ~models.Q(coverage_note="")
                & ~models.Q(method_version=""),
                name="ck_discussion_coverage",
            ),
        ]


class DiscussionWindowCount(models.Model):
    """One historical category count with its own population and denominator."""

    id = models.BigAutoField(primary_key=True)
    snapshot = models.ForeignKey(
        DiscussionWindowSnapshot, on_delete=models.PROTECT, related_name="counts"
    )
    population = models.CharField(max_length=16)
    dimension = models.CharField(max_length=24)
    definition = models.CharField(max_length=128)
    category = models.CharField(max_length=160)
    count = models.PositiveIntegerField()
    denominator = models.PositiveIntegerField()

    class Meta:
        db_table = "discussion_window_counts"
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "snapshot",
                    "population",
                    "dimension",
                    "definition",
                    "category",
                ],
                name="uq_discussion_category",
            ),
            models.CheckConstraint(
                condition=models.Q(count__lte=models.F("denominator")),
                name="ck_discussion_denominator",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    population__in=["all", "exact", "legacy", "excluded"]
                ),
                name="ck_discussion_population",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    dimension__in=[
                        "volume",
                        "language",
                        "sentiment",
                        "post_type",
                        "audience",
                        "geopolitics",
                        "classification",
                    ]
                ),
                name="ck_discussion_dimension",
            ),
            models.CheckConstraint(
                condition=~models.Q(definition="") & ~models.Q(category=""),
                name="ck_discussion_category_text",
            ),
        ]


class EventDossierDiscussionWindow(models.Model):
    """A dossier's use of a shared calculation, pinned to a dated source claim."""

    id = models.BigAutoField(primary_key=True)
    event_dossier = models.ForeignKey(
        "EventDossier", on_delete=models.PROTECT, related_name="discussion_windows"
    )
    anchor_claim = models.ForeignKey(
        "EventDossierClaim", on_delete=models.PROTECT, related_name="discussion_windows"
    )
    review = models.ForeignKey(
        "EventDossierReview",
        null=True,
        on_delete=models.PROTECT,
        related_name="discussion_windows",
    )
    snapshot = models.ForeignKey(
        DiscussionWindowSnapshot, on_delete=models.PROTECT, related_name="dossier_uses"
    )
    role = models.CharField(max_length=16)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "event_dossier_discussion_windows"
        constraints = [
            models.UniqueConstraint(
                fields=["event_dossier", "anchor_claim", "snapshot", "role", "review"],
                nulls_distinct=False,
                name="uq_ed_discussion_use",
            ),
            models.CheckConstraint(
                condition=models.Q(role__in=["before", "after", "context"]),
                name="ck_ed_discussion_role",
            ),
        ]


class EventDossier(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    event_kind_reference = models.ForeignKey(
        EventKind,
        db_column="event_kind_id",
        on_delete=models.PROTECT,
        related_name="dossiers",
    )
    identity_key = models.CharField(max_length=64, unique=True)
    first_seen_at = models.DateTimeField(default=timezone.now)
    last_seen_at = models.DateTimeField(default=timezone.now)
    next_review_at = models.DateTimeField(null=True, blank=True)
    current_review = models.ForeignKey(
        "EventDossierReview",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
    )
    merged_into = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="merged_dossiers",
    )
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "event_dossiers"
        indexes = [models.Index(fields=["next_review_at"], name="idx_ed_review_due")]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(identity_key__regex=r"^[0-9a-f]{64}$"),
                name="ck_ed_identity",
            ),
            models.CheckConstraint(
                condition=models.Q(last_seen_at__gte=models.F("first_seen_at")),
                name="ck_ed_seen_order",
            ),
            models.CheckConstraint(
                condition=~models.Q(merged_into=models.F("id")),
                name="ck_ed_merge_not_self",
            ),
        ]


class EventDossierSource(models.Model):
    event_dossier = models.ForeignKey(
        EventDossier, on_delete=models.PROTECT, related_name="sources"
    )
    post = models.ForeignKey(
        Post, null=True, on_delete=models.PROTECT, related_name="event_dossier_sources"
    )
    collection_observation = models.ForeignKey(
        CollectionObservation,
        null=True,
        on_delete=models.PROTECT,
        related_name="event_dossier_sources",
    )
    linked_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "event_dossier_sources"
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(post__isnull=False, collection_observation__isnull=True)
                    | models.Q(post__isnull=True, collection_observation__isnull=False)
                ),
                name="ck_ed_source_xor",
            ),
            models.UniqueConstraint(
                fields=["event_dossier", "post"],
                condition=models.Q(post__isnull=False),
                name="uq_ed_source_post",
            ),
            models.UniqueConstraint(
                fields=["event_dossier", "collection_observation"],
                condition=models.Q(collection_observation__isnull=False),
                name="uq_ed_source_observation",
            ),
        ]


_ed_time_columns = (
    "effective_at",
    "effective_date",
    "effective_year",
    "effective_month",
    "not_before",
    "not_after",
)
_ed_time_shape = models.Q()
for _ed_precision, _ed_present in [
    ("datetime", ("effective_at",)),
    ("day", ("effective_date",)),
    ("month", ("effective_year", "effective_month")),
    ("year", ("effective_year",)),
    ("unknown", ()),
]:
    _ed_time_shape |= models.Q(
        effective_precision=_ed_precision,
        **{
            f"{column}__isnull": column not in _ed_present
            for column in _ed_time_columns
        },
    )
_ed_time_shape |= models.Q(
    effective_precision="range",
    effective_at__isnull=True,
    effective_date__isnull=True,
    effective_year__isnull=True,
    effective_month__isnull=True,
) & (models.Q(not_before__isnull=False) | models.Q(not_after__isnull=False))


class EventDossierClaim(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    event_dossier_source = models.ForeignKey(
        EventDossierSource, on_delete=models.PROTECT, related_name="claims"
    )
    source_archive = models.ForeignKey(
        "CollectionEvidenceArchive", null=True, blank=True,
        on_delete=models.PROTECT, related_name="dossier_claims",
    )
    reported_brand = models.ForeignKey(
        Brand, to_field="nickname", null=True, blank=True,
        on_delete=models.PROTECT, related_name="dossier_claims",
    )
    reported_brand_discovery_candidate = models.ForeignKey(
        BrandDiscoveryCandidate, null=True, blank=True,
        on_delete=models.PROTECT, related_name="dossier_claims",
    )
    reported_product = models.ForeignKey(
        Product, null=True, blank=True, db_index=False,
        on_delete=models.PROTECT, related_name="dossier_claims",
    )
    reported_relationship_type = models.ForeignKey(
        ProductRelationshipType, null=True, blank=True, db_index=False, on_delete=models.PROTECT,
        related_name="reported_dossier_claims",
    )
    related_offering_name = models.TextField(null=True, blank=True)
    release_maturity_reference = models.ForeignKey(
        ReleaseMaturity, db_column="release_maturity_id", null=True, blank=True,
        on_delete=models.PROTECT, related_name="dossier_claims",
    )
    claim_kind_reference = models.ForeignKey(
        EventClaimKind,
        db_column="claim_kind_id",
        on_delete=models.PROTECT,
        related_name="dossier_claims",
    )
    event_timezone_reference = models.ForeignKey(
        TimeZone,
        db_column="event_timezone_id",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="dossier_claims",
    )
    release_access_channel_reference = models.ForeignKey(
        ReleaseAccessChannel,
        db_column="access_channel_id",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="dossier_claims",
    )
    not_before = models.DateTimeField(null=True, blank=True)
    not_after = models.DateTimeField(null=True, blank=True)
    scope_key = models.TextField()
    claim_hash = models.CharField(max_length=64, unique=True)
    extraction_version = models.TextField()
    recorded_at = models.DateTimeField(default=timezone.now)
    assertion_text = models.TextField()
    source_excerpt = models.TextField()
    source_locator = models.TextField(null=True, blank=True)
    source_hash = models.CharField(max_length=64)
    effective_at = models.DateTimeField(null=True, blank=True)
    effective_date = models.DateField(null=True, blank=True)
    effective_year = models.PositiveSmallIntegerField(null=True, blank=True)
    effective_month = models.PositiveSmallIntegerField(null=True, blank=True)
    effective_precision = models.CharField(max_length=16, default="unknown")

    class Meta:
        db_table = "event_dossier_claims"
        indexes: ClassVar[list] = [
            models.Index(fields=["reported_product"], condition=models.Q(reported_product__isnull=False),
                         name="idx_ed_claim_reported_product"),
            models.Index(MD5(Upper("assertion_text")), models.F("id"),
                         condition=models.Q(scope_key__startswith="pulse-lineage-v1:", source_archive__isnull=False),
                         name="idx_ed_lineage_hash_id"),
            models.Index(
                MD5(Upper("assertion_text")),
                models.F("id"),
                condition=(
                    models.Q(scope_key__startswith="pulse-finding-v1:")
                    | models.Q(scope_key__startswith="pulse-name-v1:")
                ),
                name="idx_ed_claim_pulse_name_hash",
            ),
            models.Index(
                MD5(Upper("related_offering_name")),
                condition=models.Q(reported_relationship_type__isnull=False),
                name="idx_ed_claim_rel_offering_hash",
            ),
            models.Index(
                fields=["scope_key"],
                condition=models.Q(extraction_version="pulse-publisher-preview-v1"),
                name="idx_ed_claim_preview_scope",
            ),
            models.Index(
                fields=["reported_brand", "recorded_at", "id"],
                include=["event_dossier_source"],
                condition=models.Q(scope_key__startswith="pulse-finding-v1:"),
                name="idx_ed_claim_finding_brand_rec",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(reported_brand__isnull=True) | models.Q(reported_brand_discovery_candidate__isnull=True),
                name="ck_ed_claim_one_owner",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(reported_relationship_type__isnull=True, related_offering_name__isnull=True)
                    | (models.Q(reported_relationship_type__isnull=False, related_offering_name__isnull=False)
                       & models.Q(related_offering_name__regex=r"\S"))
                ),
                name="ck_ed_claim_related_offering",
            ),
            models.CheckConstraint(
                condition=_ed_time_shape, name="ck_ed_claim_time_shape"
            ),
            models.CheckConstraint(
                condition=models.Q(effective_year__isnull=True)
                | models.Q(effective_year__range=(1, 9999)),
                name="ck_ed_claim_year",
            ),
            models.CheckConstraint(
                condition=models.Q(effective_month__isnull=True)
                | models.Q(effective_month__range=(1, 12)),
                name="ck_ed_claim_month",
            ),
            models.CheckConstraint(
                condition=models.Q(not_before__isnull=True)
                | models.Q(not_after__isnull=True)
                | models.Q(not_after__gte=models.F("not_before")),
                name="ck_ed_claim_range",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    claim_hash__regex=r"^[0-9a-f]{64}$",
                    source_hash__regex=r"^[0-9a-f]{64}$",
                ),
                name="ck_ed_claim_hashes",
            ),
            models.CheckConstraint(
                condition=~models.Q(scope_key="")
                & ~models.Q(extraction_version="")
                & ~models.Q(assertion_text="")
                & ~models.Q(source_excerpt=""),
                name="ck_ed_claim_text",
            ),
        ]


class EventDossierClaimCollectionJob(models.Model):
    """An evidence claim that caused or shares a collection job."""

    claim = models.ForeignKey(
        EventDossierClaim, on_delete=models.PROTECT, related_name="collection_job_links"
    )
    job = models.ForeignKey(
        CollectionJob, on_delete=models.PROTECT, related_name="dossier_claim_links"
    )
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "event_dossier_claim_collection_jobs"
        constraints = [
            models.UniqueConstraint(fields=["claim", "job"], name="uq_ed_claim_collection_job")
        ]


class EventDossierReview(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    event_dossier = models.ForeignKey(
        EventDossier, on_delete=models.PROTECT, related_name="reviews"
    )
    revision = models.PositiveIntegerField()
    supersedes = models.OneToOneField(
        "self",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="successor",
    )
    reviewed_at = models.DateTimeField()
    recorded_at = models.DateTimeField(default=timezone.now)
    evidence_cutoff_at = models.DateTimeField()
    method_version = models.TextField()
    actor = models.TextField()
    reason = models.TextField()
    run = models.ForeignKey(
        OriginalContentRun,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="event_dossier_reviews",
    )
    input_hash = models.CharField(max_length=64)
    display_title = models.TextField()
    review_state = models.CharField(max_length=16)
    significance_score = models.DecimalField(
        max_digits=8, decimal_places=4, null=True, blank=True
    )
    ranking_method = models.TextField(blank=True, default="")

    class Meta:
        db_table = "event_dossier_reviews"
        constraints = [
            models.UniqueConstraint(
                fields=["event_dossier", "revision"], name="uq_ed_review_revision"
            ),
            models.UniqueConstraint(
                fields=["event_dossier", "input_hash"], name="uq_ed_review_replay"
            ),
            models.CheckConstraint(
                condition=models.Q(revision__gte=1), name="ck_ed_review_revision"
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(revision=1, supersedes__isnull=True)
                    | models.Q(revision__gt=1, supersedes__isnull=False)
                ),
                name="ck_ed_review_prior",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    evidence_cutoff_at__lte=models.F("reviewed_at"),
                    reviewed_at__lte=models.F("recorded_at"),
                ),
                name="ck_ed_review_clocks",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    review_state__in=[
                        "provisional",
                        "confirmed",
                        "unresolved",
                        "retired",
                    ]
                ),
                name="ck_ed_review_state",
            ),
            models.CheckConstraint(
                condition=models.Q(input_hash__regex=r"^[0-9a-f]{64}$"),
                name="ck_ed_review_hash",
            ),
            models.CheckConstraint(
                condition=~models.Q(method_version="")
                & ~models.Q(actor="")
                & ~models.Q(reason="")
                & ~models.Q(display_title=""),
                name="ck_ed_review_text",
            ),
            models.CheckConstraint(
                condition=models.Q(significance_score__isnull=True, ranking_method="")
                | (
                    models.Q(significance_score__range=(-9999.9999, 9999.9999))
                    & ~models.Q(ranking_method="")
                ),
                name="ck_ed_review_ranking",
            ),
        ]


class EventDossierReviewClaim(models.Model):
    review = models.ForeignKey(
        EventDossierReview, on_delete=models.PROTECT, related_name="claim_decisions"
    )
    claim = models.ForeignKey(
        EventDossierClaim, on_delete=models.PROTECT, related_name="review_decisions"
    )
    disposition = models.CharField(max_length=16)
    reason = models.TextField()

    class Meta:
        db_table = "event_dossier_review_claims"
        constraints = [
            models.UniqueConstraint(
                fields=["review", "claim"], name="uq_ed_review_claim"
            ),
            models.CheckConstraint(
                condition=models.Q(
                    disposition__in=["accepted", "rejected", "uncertain"]
                ),
                name="ck_ed_claim_disposition",
            ),
            models.CheckConstraint(
                condition=~models.Q(reason=""), name="ck_ed_disposition_reason"
            ),
        ]


class ProductReleaseDetail(models.Model):
    review = models.OneToOneField(
        EventDossierReview,
        primary_key=True,
        on_delete=models.PROTECT,
        related_name="product_release",
    )
    product = models.ForeignKey(
        Product,
        to_field="product_key",
        db_column="product_key",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="release_reviews",
    )
    observed_name = models.TextField()
    native_identifier = models.TextField(null=True, blank=True)
    version_label = models.TextField(null=True, blank=True)
    variant = models.TextField(null=True, blank=True)
    release_maturity_reference = models.ForeignKey(
        ReleaseMaturity,
        db_column="release_maturity_id",
        on_delete=models.PROTECT,
        related_name="reviewed_releases",
    )
    release_availability_reference = models.ForeignKey(
        ReleaseAvailabilityState,
        db_column="availability_state_id",
        on_delete=models.PROTECT,
        related_name="reviewed_releases",
    )
    disclosure_state = models.CharField(
        max_length=16, default="unknown",
        choices=[(value, value) for value in ("unknown", "unannounced", "announced")],
    )
    release_issuer_company = models.ForeignKey(
        Company,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="release_reviews",
    )

    class Meta:
        db_table = "product_release_details"
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(observed_name="") & (models.Q(native_identifier__isnull=True) | ~models.Q(native_identifier="")),
                name="ck_ed_release_identity",
            ),
            models.CheckConstraint(
                condition=models.Q(disclosure_state__in=["unknown", "unannounced", "announced"]),
                name="ck_ed_release_disclosure",
            ),
        ]


class PersonnelChangeDetail(models.Model):
    review = models.OneToOneField(
        EventDossierReview,
        primary_key=True,
        on_delete=models.PROTECT,
        related_name="personnel_change",
    )
    person = models.ForeignKey(
        Person,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="change_reviews",
    )
    observed_person_name = models.TextField()
    change_type_reference = models.ForeignKey(
        PersonnelChangeType,
        db_column="change_kind_id",
        on_delete=models.PROTECT,
        related_name="reviewed_changes",
    )
    from_affiliation = models.ForeignKey(
        PersonBrandAffiliation,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="departing_reviews",
    )
    to_affiliation = models.ForeignKey(
        PersonBrandAffiliation,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="arriving_reviews",
    )
    from_organization_name = models.TextField(null=True, blank=True)
    to_organization_name = models.TextField(null=True, blank=True)
    from_title = models.TextField(null=True, blank=True)
    to_title = models.TextField(null=True, blank=True)

    class Meta:
        db_table = "personnel_change_details"
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(observed_person_name=""), name="ck_ed_person_name"
            ),
            models.CheckConstraint(
                condition=models.Q(person__isnull=False)
                | models.Q(from_affiliation__isnull=True, to_affiliation__isnull=True),
                name="ck_ed_person_role_owner",
            ),
        ]


class SearchProviderCircuit(models.Model):
    """Durable health and request pacing for a search-provider purpose."""

    purpose = models.CharField(max_length=32, primary_key=True)
    provider = models.CharField(max_length=32, blank=True, default="")
    endpoint_family = models.CharField(max_length=64, blank=True, default="")
    credential_purpose = models.CharField(max_length=32, blank=True, default="")
    consecutive_failures = models.PositiveIntegerField(default=0)
    open_until = models.DateTimeField(null=True, blank=True)
    probe_lease_until = models.DateTimeField(null=True, blank=True)
    probe_owner = models.UUIDField(null=True, blank=True)
    next_fallback_request_at = models.DateTimeField(null=True, blank=True)
    fallback_owner = models.UUIDField(null=True, blank=True)
    fallback_lease_until = models.DateTimeField(null=True, blank=True)
    observed_nonempty_streak = models.PositiveIntegerField(default=0)
    last_nonempty_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "search_provider_circuits"

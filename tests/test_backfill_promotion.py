"""Actual staged collection/export and isolated destination-like import fixtures."""
import copy
import json
from io import StringIO
from uuid import uuid4

import pytest
from django.core.management import call_command

from core.collection_capture import run_report_document
from core.models import (
    Account,
    CollectionJob,
    CollectionObservation,
    Post,
    PostBrandMention,
    PostEnrichmentState,
)
from monitor import backfill_promotion as promotion
from monitor.backfill_collection import execute_job
from tests.test_backfill_collection import live_writer  # noqa: F401
from tests.test_backfill_prefetch import http_pages, pipeline  # noqa: F401
from tests.test_backfill_staging import result_for, staged_job

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db(transaction=True)]


def seal(package):
    package["sha256"] = promotion.signature({k: v for k, v in package.items() if k != "sha256"})
    return package


@pytest.fixture
def exported(http_pages, monkeypatch):  # noqa: F811
    job = staged_job(monkeypatch, 2)
    with http_pages(result_for):
        execute_job(job.pk, collection_options={"concurrency": 2})
    package = promotion.export_posts(job.pk)
    assert len(package["ids"]) == 2
    # One isolated test DB: source collection remains intact. A detached package
    # represents another source DB; tests never connect to production.
    package["source"]["database"]["name"] = "separate_staging_fixture"
    return seal(package)


def destination_package(package, *, new_authors=True):
    p = copy.deepcopy(package)
    ids = {i: "promoted-" + i for i in p["ids"]}
    accounts = {r["account_key"]: str(uuid4()) for r in p["rows"]["Account"]}
    for name, records in p["rows"].items():
        for row in records:
            for key in ("tweet_id", "post_id", "first_source_post_id", "quoted_status_id_id"):
                if key in row and row[key] in ids:
                    row[key] = ids[row[key]]
            if name == "Post":
                row["author_id"] = accounts[row["author_id"]]
            elif name == "Account":
                row["account_key"] = accounts[row["account_key"]]
                if new_authors:
                    for key in ("external_identifier", "normalized_identifier", "author_id", "handle", "normalized_handle"):
                        if row.get(key):
                            row[key] = "promoted-" + row[key]
            elif "account_id" in row:
                row["account_id"] = accounts[row["account_id"]]
            if new_authors:
                for key in ("native_author_id", "native_account_id"):
                    if row.get(key):
                        row[key] = "promoted-" + row[key]
    p["ids"] = sorted(ids.values())
    p["next_after"] = p["ids"][-1]
    return seal(p)


def test_export_command_keyset_and_frozen_file(exported, tmp_path):
    output, stdout = tmp_path / "page.json", StringIO()
    call_command("transfer_backfill", "export", job=exported["source"]["job_id"], output=output,
                 limit=1, stdout=stdout)
    first = json.loads(output.read_text())
    assert len(first["ids"]) == 1
    second = promotion.export_posts(exported["source"]["job_id"], after=first["next_after"], limit=1)
    assert first["ids"] + second["ids"] == exported["ids"]
    assert promotion.export_posts(exported["source"]["job_id"], after=second["next_after"]) is None
    assert output.stat().st_mode & 0o077 == 0
    assert json.loads(stdout.getvalue())["sha256"] == first["sha256"]


@pytest.mark.parametrize("new_authors", [False, True])
def test_transfer_remaps_accounts_preserves_typed_records_and_retries(exported, new_authors):
    package = destination_package(exported, new_authors=new_authors)
    before = Account.objects.count()
    target = promotion.database_identity()
    inspection = promotion.promote_posts(package, target=target)
    assert inspection["existing_posts"] == 0
    assert not Post.objects.filter(pk__in=package["ids"]).exists()
    result = promotion.promote_posts(package, target=target, execute=True)
    assert result["new_post_ids"] == package["ids"]
    assert result["twitterapi_requests"] == result["model_requests"] == 0
    assert Account.objects.count() == before + (2 if new_authors else 0)
    for row in package["rows"]["Post"]:
        post = Post.objects.get(pk=row["tweet_id"])
        assert post.text == row["text"]
        assert post.fetched_at == Post._meta.get_field("fetched_at").to_python(row["fetched_at"])
        assert str(post.author_id) != row["author_id"]
        assert post.author.profile_snapshots.exists()
        state = post.enrichment_state
        assert state.translation_status == state.classification_status == "pending"
        assert str(state.source_collection_job_id) == result["job_id"]
        expected = {f.attname: f.to_python(row[f.attname]) for f in promotion.fields(Post)}
        expected["author_id"] = post.author_id
        assert {f.attname: f.value_from_object(post) for f in promotion.fields(Post)} == expected
    assert set(CollectionObservation.objects.filter(run_id=result["run_id"]).values_list("post_id", flat=True)) == set(package["ids"])
    assert PostBrandMention.objects.filter(post_id__in=package["ids"]).count() == len(package["rows"]["PostBrandMention"])
    assert promotion.promote_posts(package, target=target, execute=True)["replayed"]


def test_existing_live_post_account_and_enrichment_are_unchanged(exported):
    post = Post.objects.get(pk=exported["ids"][0])
    Post.objects.filter(pk=post.pk).update(text="newer live text", like_count=999)
    Account.objects.filter(pk=post.author_id).update(display_name="newer live name")
    PostEnrichmentState.objects.filter(post=post).update(translation_status="succeeded", classification_status="succeeded")
    posts_before = list(Post.objects.order_by("pk").values())
    states_before = list(PostEnrichmentState.objects.order_by("pk").values())
    accounts_before = list(Account.objects.order_by("pk").values())
    result = promotion.promote_posts(exported, target=promotion.database_identity(), execute=True)
    assert result["existing_posts"] == 2 and result["new_post_ids"] == []
    assert list(Post.objects.order_by("pk").values()) == posts_before
    assert list(PostEnrichmentState.objects.order_by("pk").values()) == states_before
    assert list(Account.objects.order_by("pk").values()) == accounts_before


def test_failure_after_post_insert_rolls_back_entire_cohort(exported, monkeypatch):
    package = destination_package(exported)
    before = (Post.objects.count(), Account.objects.count(), CollectionJob.objects.count())
    original = promotion.insert_rows
    def failing(model, records):
        if model is PostBrandMention:
            raise ValueError("fixture relation failure")
        return original(model, records)
    monkeypatch.setattr(promotion, "insert_rows", failing)
    with pytest.raises(ValueError, match="relation failure"):
        promotion.promote_posts(package, target=promotion.database_identity(), execute=True)
    assert (Post.objects.count(), Account.objects.count(), CollectionJob.objects.count()) == before
    monkeypatch.setattr(promotion, "insert_rows", original)
    assert len(promotion.promote_posts(package, target=promotion.database_identity(), execute=True)["new_post_ids"]) == 2


@pytest.mark.parametrize("fault", ["hash", "schema", "identity", "source_target", "target", "field", "timestamp"])
def test_corrupt_or_wrong_destination_package_refused_before_writes(exported, fault):
    package = destination_package(exported)
    target = promotion.database_identity()
    if fault == "hash":
        package["sha256"] = "0" * 64
    elif fault == "schema":
        package["schema"] = "old-schema"; seal(package)
    elif fault == "identity":
        package["rows"]["Account"][0]["normalized_identifier"] = "wrong"; seal(package)
    elif fault == "source_target":
        package["source"]["database"] = {**target, "user": "different-role"}; seal(package)
    elif fault == "target":
        target["name"] = "wrong"
    elif fault == "field":
        package["rows"]["Post"][0]["unexpected"] = True; seal(package)
    else:
        package["rows"]["Post"][0]["created_at_epoch"] = 1; seal(package)
    before = (Post.objects.count(), CollectionJob.objects.count())
    with pytest.raises(ValueError):
        promotion.promote_posts(package, target=target, execute=True)
    assert (Post.objects.count(), CollectionJob.objects.count()) == before


def test_quote_parents_arriving_later_reconcile_only_unchanged_new_posts(exported):
    package = destination_package(exported)
    for row in package["rows"]["Post"]:
        row["quoted_status_id_id"] = "late-parent"
    seal(package)
    target = promotion.database_identity()
    promotion.promote_posts(package, target=target, execute=True)
    assert promotion.reconcile_quotes(package, target=target)["pending"] == package["ids"]
    Post.objects.create(tweet_id="late-parent", text="parent")
    Post.objects.filter(pk=package["ids"][1]).update(text="newer edited text")
    result = promotion.reconcile_quotes(package, target=target, execute=True)
    assert result["attached"] == package["ids"][:1]
    assert result["changed"] == package["ids"][1:]
    assert Post.objects.get(pk=package["ids"][1]).quoted_status_id_id is None
    assert promotion.reconcile_quotes(package, target=target, execute=True)["already_attached"] == package["ids"][:1]


def test_promotion_respects_real_live_writer(exported, live_writer):  # noqa: F811
    package = destination_package(exported)
    with live_writer(), pytest.raises(ValueError, match="waiting for live writer"):
        promotion.promote_posts(package, target=promotion.database_identity(), execute=True)
    assert not Post.objects.filter(pk__in=package["ids"]).exists()


def test_promote_command_defaults_to_read_only(exported, tmp_path):
    package = destination_package(exported)
    source = tmp_path / "package.json"
    source.write_bytes(promotion.encoded(package))
    target = promotion.database_identity()
    stdout = StringIO()
    call_command("transfer_backfill", "promote", package=source, target_host=target["host"],
                 target_name=target["name"], target_user=target["user"], stdout=stdout)
    assert json.loads(stdout.getvalue())["posts"] == 2
    assert not Post.objects.filter(pk__in=package["ids"]).exists()


def test_live_arriving_during_promotion_rolls_back_and_gets_writer(exported, monkeypatch):
    import time
    from concurrent.futures import ThreadPoolExecutor

    from django.db import connections

    from monitor.run_lock import backfill_yield_requested, harvest_writer_lock

    package = destination_package(exported)
    original = promotion.insert_rows
    pending = []
    def live():
        try:
            with harvest_writer_lock(execution_mode="live", entrypoint="test.promotion.queued",
                                     wait_for_backfill_seconds=10) as lease:
                return lease.acquired
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=1) as pool:
        def insert(model, records):
            value = original(model, records)
            if model is Post:
                pending.append(pool.submit(live))
                until = time.monotonic() + 5
                while not backfill_yield_requested() and time.monotonic() < until:
                    time.sleep(.01)
                assert backfill_yield_requested()
            return value
        monkeypatch.setattr(promotion, "insert_rows", insert)
        with pytest.raises(ValueError, match="yielding to live writer"):
            promotion.promote_posts(package, target=promotion.database_identity(), execute=True)
        assert pending[0].result(timeout=10)
    assert not Post.objects.filter(pk__in=package["ids"]).exists()


def test_promoted_cohort_is_visible_to_existing_enrichment_command(exported):
    package = destination_package(exported)
    result = promotion.promote_posts(package, target=promotion.database_identity(), execute=True)
    stdout = StringIO()
    call_command("backfill", collection_job=result["job_id"], enrich_direct=True, status=True,
                 stdout=stdout)
    status = json.loads(stdout.getvalue())
    assert status["source_collection_job"] == result["job_id"]
    assert status["cohort_count"] == status["pending_count"] == 2
    assert status["model_requests_sent"] == status["twitterapi_requests"] == 0
    assert status["status"] == "partial"


def test_live_arriving_during_quote_repair_rolls_back_links(exported, monkeypatch):
    import time
    from concurrent.futures import ThreadPoolExecutor

    from django.db import connections
    from django.db.models import QuerySet

    from monitor.run_lock import backfill_yield_requested, harvest_writer_lock

    package = destination_package(exported)
    for row in package["rows"]["Post"]:
        row["quoted_status_id_id"] = "late-parent"
    seal(package)
    target = promotion.database_identity()
    result = promotion.promote_posts(package, target=target, execute=True)
    Post.objects.create(tweet_id="late-parent", text="parent")
    original = QuerySet.update
    pending = []

    def live():
        try:
            with harvest_writer_lock(execution_mode="live", entrypoint="test.promotion.quotes.queued",
                                     wait_for_backfill_seconds=10) as lease:
                return lease.acquired
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        def update(queryset, **values):
            count = original(queryset, **values)
            if queryset.model is Post and "quoted_status_id_id" in values:
                pending.append(pool.submit(live))
                until = time.monotonic() + 5
                while not backfill_yield_requested() and time.monotonic() < until:
                    time.sleep(.01)
                assert backfill_yield_requested()
            return count
        monkeypatch.setattr(QuerySet, "update", update)
        with pytest.raises(ValueError, match="yielding to live writer"):
            promotion.reconcile_quotes(package, target=target, execute=True)
        assert pending[0].result(timeout=10)
    assert not Post.objects.filter(pk__in=package["ids"], quoted_status_id__isnull=False).exists()
    assert "quote_reconciliation" not in run_report_document(CollectionJob.objects.get(pk=result["job_id"]).last_success)


def test_lookup_foreign_keys_remap_by_natural_key_across_divergent_pks(exported):
    from core.collection_capture import archive_legacy
    from core.models import (
        AccountProfileSnapshot,
        AccountVerificationType,
        Geolocation,
        ProviderLabelDisplayType,
        ProviderLabelType,
        ProviderLinkType,
        XAccountDetail,
    )

    geo = Geolocation.objects.filter(geonames_id=6252001).first() or Geolocation.objects.create(
        geonames_id=6252001,
        place_kind=Geolocation.Kind.COUNTRY_AREA,
        iso2_country_code="US",
        source_archive=archive_legacy({"geo": "US"}),
    )
    vtype, _ = AccountVerificationType.objects.get_or_create(data_source_id="x", code="Business")
    link_type, _ = ProviderLinkType.objects.get_or_create(data_source_id="x", code="DeepLink")
    label_type, _ = ProviderLabelType.objects.get_or_create(data_source_id="x", code="BusinessLabel")
    disp_type, _ = ProviderLabelDisplayType.objects.get_or_create(data_source_id="x", code="Badge")

    # Attach all 5 lookup FKs to the source rows, export cleanly, then rewrite every lookup PK
    # to synthetic divergent IDs (+100000) while preserving natural keys in package["lookups"].
    src_post = Post.objects.get(pk=exported["ids"][0])
    Account.objects.filter(pk=src_post.author_id).update(based_in_location=geo, profile_location=geo)
    XAccountDetail.objects.update_or_create(
        account_id=src_post.author_id,
        defaults={
            "verified_type": vtype,
            "affiliate_label_url_type": link_type,
            "affiliate_label_user_label_type": label_type,
            "affiliate_label_user_label_display_type": disp_type,
            "identity_profile_label_url_type": link_type,
            "identity_profile_label_user_label_type": label_type,
            "identity_profile_label_user_label_display_type": disp_type,
        },
    )
    Post.objects.filter(pk=src_post.pk).update(author_geolocation=geo, author_verified_type=vtype)
    AccountProfileSnapshot.objects.filter(account_id=src_post.author_id).update(
        geolocation=geo,
        verified_type=vtype,
        affiliate_label_type=label_type,
        affiliate_display_type=disp_type,
    )

    fresh = promotion.export_posts(exported["source"]["job_id"])
    fresh["source"]["database"]["name"] = "separate_staging_fixture"
    assert set(fresh["lookups"]) == {
        "Geolocation",
        "AccountVerificationType",
        "ProviderLinkType",
        "ProviderLabelType",
        "ProviderLabelDisplayType",
    }

    package = destination_package(fresh, new_authors=True)
    remap_synthetic = {
        "Geolocation": (geo.pk, geo.pk + 100000),
        "AccountVerificationType": (vtype.pk, vtype.pk + 100000),
        "ProviderLinkType": (link_type.pk, link_type.pk + 100000),
        "ProviderLabelType": (label_type.pk, label_type.pk + 100000),
        "ProviderLabelDisplayType": (disp_type.pk, disp_type.pk + 100000),
    }
    for model_name, (old_pk, synth_pk) in remap_synthetic.items():
        package["lookups"][model_name] = {
            str(synth_pk): package["lookups"][model_name][str(old_pk)]
        }
    for model in promotion.MODELS:
        for field in promotion._lookup_fields(model):
            old_pk, synth_pk = remap_synthetic[field.related_model.__name__]
            for row in package["rows"][model.__name__]:
                if row.get(field.attname) == old_pk:
                    row[field.attname] = synth_pk
    seal(package)

    target = promotion.database_identity()
    result = promotion.promote_posts(package, target=target, execute=True)
    assert len(result["new_post_ids"]) == 2
    promoted_post = Post.objects.select_related("author__x_details").get(pk="promoted-" + src_post.pk)
    assert promoted_post.author_geolocation_id == geo.pk
    assert promoted_post.author_verified_type_id == vtype.pk
    assert promoted_post.author.based_in_location_id == geo.pk
    assert promoted_post.author.profile_location_id == geo.pk
    detail = promoted_post.author.x_details
    assert detail.verified_type_id == vtype.pk
    assert detail.affiliate_label_url_type_id == link_type.pk
    assert detail.affiliate_label_user_label_type_id == label_type.pk
    assert detail.affiliate_label_user_label_display_type_id == disp_type.pk
    snap = promoted_post.author.profile_snapshots.first()
    assert snap.geolocation_id == geo.pk
    assert snap.verified_type_id == vtype.pk
    assert snap.affiliate_label_type_id == label_type.pk
    assert snap.affiliate_display_type_id == disp_type.pk

    # Missing target lookup natural key must refuse before any write.
    missing_pkg = destination_package(fresh, new_authors=True)
    missing_pkg["lookups"]["Geolocation"][str(geo.pk)] = {"geonames_id": 999999999}
    seal(missing_pkg)
    with pytest.raises(ValueError, match="lookup reference missing"):
        promotion.promote_posts(missing_pkg, target=target, execute=True)


def test_relocated_database_export_requires_verified_receipt(
    http_pages, tmp_path, monkeypatch  # noqa: F811
):
    from monitor.backfill_database import relocated_database
    from tests.test_backfill_database_relocation import moved_job, receipt_for

    monkeypatch.setattr(
        "monitor.backfill_database.copy_verified", lambda sha: sha == "a" * 64
    )
    monkeypatch.setenv("X_MONITOR_DEPLOYMENT_ENVIRONMENT", "backfill")
    job = moved_job()
    receipt_path, receipt_sha = receipt_for(job, tmp_path)
    with relocated_database(receipt_path, receipt_sha), http_pages(result_for):
        execute_job(job.pk, collection_options={"concurrency": 1})

    # Without relocation receipt, export fails closed.
    with pytest.raises(ValueError):
        promotion.export_posts(job.pk)

    out_path = tmp_path / "relocated_export.json"
    stdout = StringIO()
    call_command(
        "transfer_backfill",
        "export",
        job=str(job.pk),
        output=out_path,
        relocation_receipt=receipt_path,
        relocation_sha256=receipt_sha,
        stdout=stdout,
    )
    exported_pkg = json.loads(out_path.read_text())
    assert len(exported_pkg["ids"]) == 1
    assert exported_pkg["source"]["database"] == promotion.database_identity()
    assert json.loads(stdout.getvalue())["sha256"] == exported_pkg["sha256"]


def test_partial_source_job_export_requires_explicit_opt_in_and_preserves_provenance(
    exported, tmp_path
):
    job = CollectionJob.objects.get(pk=exported["source"]["job_id"])
    CollectionJob.objects.filter(pk=job.pk).update(state="paused", last_success=None)

    # Strict default still refuses non-completed jobs.
    with pytest.raises(ValueError, match="completed direct-staging collection required"):
        promotion.export_posts(job.pk)

    out_path = tmp_path / "partial_export.json"
    stdout = StringIO()
    call_command(
        "transfer_backfill",
        "export",
        job=str(job.pk),
        output=out_path,
        allow_partial=True,
        stdout=stdout,
    )
    partial_pkg = json.loads(out_path.read_text())
    assert partial_pkg["ids"] == exported["ids"]
    assert partial_pkg["source"]["source_job_state"] == "paused"

    partial_pkg["source"]["database"]["name"] = "separate_staging_fixture"
    promoted_pkg = destination_package(seal(partial_pkg), new_authors=True)
    result = promotion.promote_posts(
        promoted_pkg, target=promotion.database_identity(), execute=True
    )
    assert result["new_post_ids"] == promoted_pkg["ids"]
    promoted_job = CollectionJob.objects.get(pk=result["job_id"])
    assert promoted_job.scope["source"]["source_job_state"] == "paused"


def test_existing_legacy_handle_post_accepted_only_when_immutable_content_matches(
    exported,
):
    target = promotion.database_identity()
    package = destination_package(exported, new_authors=True)
    # Pre-seed the first promoted post under a legacy v1 handle:* placeholder account.
    first_post_row = package["rows"]["Post"][0]
    first_author_row = next(
        a for a in package["rows"]["Account"] if a["account_key"] == first_post_row["author_id"]
    )
    legacy_account = Account.objects.create(
        data_source_id="x",
        external_identifier=f"handle:{first_author_row['handle'] or 'legacy_user'}",
        normalized_identifier=f"handle:{first_author_row['handle'] or 'legacy_user'}",
        author_id=f"handle:{first_author_row['handle'] or 'legacy_user'}",
        handle=first_author_row["handle"] or "legacy_user",
        normalized_handle=(first_author_row["handle"] or "legacy_user").casefold(),
    )
    existing_post = Post.objects.create(
        tweet_id=first_post_row["tweet_id"],
        text=first_post_row["text"],
        created_at=Post._meta.get_field("created_at").to_python(first_post_row["created_at"]),
        created_at_epoch=first_post_row["created_at_epoch"],
        author=legacy_account,
    )

    # Identical (tweet_id, created_at, text) succeeds without touching the existing row.
    result = promotion.promote_posts(package, target=target, execute=True)
    assert result["existing_posts"] == 1
    assert first_post_row["tweet_id"] not in result["new_post_ids"]
    assert len(result["new_post_ids"]) == 1
    existing_post.refresh_from_db()
    assert existing_post.author_id == legacy_account.pk

    # Divergent text on an existing post with a different author must still fail closed.
    bad_pkg = destination_package(exported, new_authors=True)
    bad_pkg["rows"]["Post"][0]["text"] = "different text for same tweet id"
    seal(bad_pkg)
    with pytest.raises(ValueError, match="existing Post author identity mismatch"):
        promotion.promote_posts(bad_pkg, target=target, execute=True)

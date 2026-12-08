"""Identity stop covers saved findings and saved acquisition recovery together."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event

import httpx
import pytest
from django.db import connection, connections, transaction
from django.utils import timezone

from core import models
from core import product_release_acquisition as acquisition
from core.product_release_detection_queue import enqueue_posts
from core.product_release_dossiers import record_release_report
from monitor import pulse_control, pulse_processing

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def control(monkeypatch, tmp_path, settings):
    monkeypatch.setenv("X_MONITOR_CLASSIFIER_PIPELINE", "compressed8_pulse_v1")
    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    # These tests exercise collection/integration, never a broker or live provider.
    monkeypatch.setattr(acquisition, "_dispatch_if_enabled", lambda job: None)
    pulse_control.initialize(directory=tmp_path, state="stopped", actor="fixture", reason="test")
    return tmp_path


def request_state(state):
    row = pulse_control.read_status()
    return pulse_control.request_state(
        state, expected_revision=row["desired_revision"], actor="fixture", reason="test",
    )


def queued_capture_job(name):
    """Register an exact capture from a saved release report."""
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hugging Face", "source_type": "model_adoption"},
    )
    url = f"https://huggingface.co/lab/{name}"
    post = models.Post.objects.create(tweet_id=f"capture-{name}", text=f"Announcing {name} {url}")
    dossier, _, _ = record_release_report(
        post=post, record={"model_name": name, "source_url": url},
        release_identity=f"control-{name}", observed_name=name, source_url=url,
        maturity_code="unknown", release_value=None, release_precision="unknown", extraction_version="test",
    )
    claim = models.EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=dossier, claim_kind_reference__code="release_report",
    )
    return acquisition.queue_hf_name_search(claim.pk)


def captured_job(*, name="Model4"):
    """Real collection/capture through an offline HTTP transport."""
    job = queued_capture_job(name)
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"id": f"lab/{name}"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = acquisition.execute_hf_name_search(job.pk, client=client)
    job.refresh_from_db()
    scope = job.last_success.scopes.get(scope_kind="release_integration")
    assert len(requests) == result["physical_requests"] == 1
    assert job.last_success.observations.count() == 1
    assert models.CollectionRequest.objects.filter(attempt__run=job.last_success).count() == 1
    return job, scope, result


def recover(job):
    def forbidden(request):
        pytest.fail(f"Saved integration attempted a provider request: {request.url}")

    with httpx.Client(transport=httpx.MockTransport(forbidden)) as client:
        return acquisition.drain_due_hf_acquisitions(
            client=client, execute=True, job_ids=[str(job.pk)],
        )


def saved_posts(monkeypatch, count=1):
    from core import classified_product_releases, product_identity

    posts = []
    for number in range(count):
        post = models.Post.objects.create(tweet_id=f"identity-{number}", text="Saved release evidence")
        models.PostEnrichmentState.objects.create(post=post)
        enqueue_posts([post.pk])
        posts.append(post)
    # Inject only the saved evidence read; exercise the actual drain, transactions,
    # queue completion, global lock and operator acknowledgements.
    monkeypatch.setattr(classified_product_releases, "read_publication_findings", lambda post_id: (
        {"anchor_claim_id": post_id},
    ))

    def associate(**kwargs):
        # Synthetic IDs are not domain evidence. Keep the actual queue/lock
        # path and ensure association follows the committed identity write.
        assert not connection.in_atomic_block
        assert pulse_control.read_status()["status"] in {"stop_requested", "running"}
        return {"status": "complete", "merged_ids": [], "more_remaining": False}

    monkeypatch.setattr(product_identity, "reconcile_product_release_events", associate)
    return posts


@pytest.mark.parametrize("pipeline", ["compressed8_pulse_v1", "two_role"])
def test_stopped_recovery_keeps_capture_pending_until_resume(control, monkeypatch, settings, pipeline):
    from core import product_release_source_queue, source_metric_projection
    from monitor.tasks import recover_due_product_releases

    monkeypatch.setenv("X_MONITOR_CLASSIFIER_PIPELINE", pipeline)
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    job, scope, result = captured_job()
    assert result["integration"]["status"] == "stopped"
    assert not models.Product.objects.exists()
    # Keep this recovery regression on its real saved-finding/acquisition paths.
    monkeypatch.setattr(product_release_source_queue, "drain_mapping_reconciliations", lambda **kw: {})
    monkeypatch.setattr(product_release_source_queue, "drain_observations", lambda **kw: {})
    monkeypatch.setattr(source_metric_projection, "recover_release_projection_followups", lambda **kw: {})
    monkeypatch.setattr(acquisition, "recover_release_registrations", lambda **kw: {})
    recovered = recover_due_product_releases()
    assert recovered["detection"]["status"] == "stopped"
    assert recovered["jobs"] == []  # Blocked identity work does not consume capture slots.
    assert recovered["provider_calls"] == 0
    scope.refresh_from_db()
    assert scope.outcome == "pending" and scope.raw_count == 0 and scope.retry_at is None
    assert not models.Product.objects.exists()
    assert job.last_success.observations.get().product_id is None
    request_state("running")
    resumed = recover(job)
    assert resumed["provider_calls"] == 0
    assert resumed["jobs"][0]["integration"]["status"] == "complete"
    assert models.Product.objects.get().repo_id == "lab/Model4"
    assert job.last_success.observations.get().product_id is not None
    scope.refresh_from_db()
    assert scope.outcome == "complete" and scope.raw_count == 0


def test_unconfigured_control_still_drains_saved_findings(monkeypatch, settings):
    from monitor import pulse_processing

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    settings.PULSE_CONTROL_DIRECTORY = ""
    settings.PULSE_CONTROL_R2_BUCKET = ""
    monkeypatch.setenv("X_MONITOR_CLASSIFIER_PIPELINE", "two_role")
    calls = []
    monkeypatch.setattr(pulse_processing, "drain_posts", lambda **kwargs: calls.append(kwargs) or {"processed": 1})
    result = pulse_processing.process_saved_findings(limit=3, max_seconds=5)
    assert result == {"status": "uncontrolled", "provider_calls": 0, "processed": 1}
    assert calls == [{"limit": 3, "max_seconds": 5, "classified_only": True}]


def test_unavailable_control_defers_without_spending_failure_retries(control, settings):
    settings.PULSE_CONTROL_DIRECTORY = ""
    job, scope, result = captured_job()
    assert result["integration"]["status"] == "unavailable"
    for _ in range(4):
        assert recover(job)["jobs"][0]["integration"]["status"] == "unavailable"
    scope.refresh_from_db()
    assert scope.outcome == "pending" and scope.raw_count == 0 and scope.retry_at is None
    assert not models.Product.objects.exists()
    settings.PULSE_CONTROL_DIRECTORY = str(control)
    request_state("running")
    assert recover(job)["jobs"][0]["integration"]["status"] == "complete"


def test_two_role_keeps_configured_identity_control_when_background_disabled(control, monkeypatch):
    monkeypatch.setenv("X_MONITOR_CLASSIFIER_PIPELINE", "two_role")
    _job, scope, result = captured_job()
    assert result["integration"]["status"] == "stopped"
    scope.refresh_from_db()
    assert scope.outcome == "pending"
    assert not models.Product.objects.exists()
    assert pulse_control.read_status()["status"] == "stopped"


def test_stop_between_posts_acknowledges_only_after_first_commit(control, monkeypatch):
    from core import product_release_dossiers

    posts = saved_posts(monkeypatch, count=2)
    request_state("running")
    calls, committed_states = [], []

    def resolve(*, claim_id):
        assert connection.in_atomic_block
        calls.append(claim_id)
        models.Product.objects.create(repo_id=f"fixture/{claim_id}", display_name=claim_id)
        if len(calls) == 1:
            request_state("stopped")
            assert pulse_control.read_status()["status"] == "stop_requested"
            transaction.on_commit(lambda: committed_states.append(pulse_control.read_status()["status"]))
        return {"status": "resolved"}

    monkeypatch.setattr(product_release_dossiers, "resolve_saved_release_finding", resolve)
    result = pulse_processing.process_saved_findings()
    assert calls == [posts[0].pk]
    assert committed_states == ["stop_requested"]
    assert result["status"] == pulse_control.read_status()["status"] == "stopped"
    assert result["processed"] == 1 and result["failed"] == 0
    second = models.ProductReleaseDetectionState.objects.get(post=posts[1])
    assert second.completed_at is None and second.attempts == 0
    request_state("running")
    assert pulse_processing.process_saved_findings()["processed"] == 1
    assert calls == [post.pk for post in posts]


@pytest.mark.parametrize("owner", ["processor", "acquisition"])
def test_global_lock_excludes_both_identity_writers(control, monkeypatch, owner):
    from core import product_release_dossiers

    _job, scope, _ = captured_job()
    saved_posts(monkeypatch)
    request_state("running")
    entered, finish = Event(), Event()
    original = acquisition._integrate_acquisition_run

    def held_operation(*args, **kwargs):
        assert connection.in_atomic_block
        entered.set()
        assert finish.wait(10), "test did not release the identity transaction"
        if owner == "acquisition":
            return original(*args, **kwargs)
        return {"status": "resolved"}

    if owner == "processor":
        monkeypatch.setattr(product_release_dossiers, "resolve_saved_release_finding", held_operation)
    else:
        monkeypatch.setattr(acquisition, "_integrate_acquisition_run", held_operation)

    def worker():
        try:
            if owner == "processor":
                return pulse_processing.process_saved_findings()
            return acquisition.integrate_acquisition_run(scope.run_id)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(worker)
        try:
            assert entered.wait(10), "identity worker never entered its transaction"
            request_state("stopped")
            assert pulse_processing.process_saved_findings()["status"] == "busy"
            assert acquisition.integrate_acquisition_run(scope.run_id)["status"] == "busy"
            assert pulse_control.read_status()["status"] == "stop_requested"
            assert not models.Product.objects.exists()
        finally:
            finish.set()
        result = future.result(timeout=10)
        if owner == "processor":
            assert result["processed"] == 1 and result["failed"] == 0
        else:
            assert result["status"] == "complete"
    assert pulse_control.read_status()["status"] == "stopped"
    scope.refresh_from_db()
    assert scope.raw_count == 0
    if owner == "processor":
        assert scope.outcome == "pending"
        assert not models.Product.objects.exists()
    else:
        assert scope.outcome == "complete"
        assert models.Product.objects.get().repo_id == "lab/Model4"


def test_nested_integration_cannot_acknowledge_before_outer_commit(control):
    job, scope, _ = captured_job()
    request_state("running")
    with pulse_processing.identity_application():
        with transaction.atomic():
            request_state("stopped")
            result = acquisition.integrate_acquisition_run(scope.run_id)
            assert result["status"] == "complete"
            assert models.Product.objects.exists()
            assert pulse_control.read_status()["status"] == "stop_requested"
        assert pulse_control.read_status()["status"] == "stop_requested"
    assert pulse_control.read_status()["status"] == "stopped"
    assert job.last_success.observations.get().product_id is not None


def test_unrelated_transaction_defers_lock_until_commit(control):
    _job, scope, _ = captured_job()
    request_state("running")
    with transaction.atomic():
        models.CollectionScopeRun.objects.select_for_update().get(pk=scope.pk)
        assert acquisition.integrate_acquisition_run(scope.run_id)["status"] == "transaction_pending"
        assert not models.Product.objects.exists()
    assert models.Product.objects.get().repo_id == "lab/Model4"
    assert pulse_control.read_status()["status"] == "running"


def test_github_capture_identity_waits_for_resume_without_refetch(control):
    from core.collection_identity import review_github_mapping
    from core.product_release_pipeline import persist_source
    from core.product_release_sources import stored_posts
    from tests.test_collection_identity import identities

    _, _account, subject, repo = identities()
    mapping = review_github_mapping(subject=subject, repo=repo, role="dedicated_model",
        evidence_url="https://github.com/publisher/family", reviewed_by="fixture")
    post = models.Post.objects.create(tweet_id="github-stopped-control", text="We release https://github.com/publisher/family")
    # Saved post intake creates the report but the identity mapping must stay stopped.
    persist_source(stored_posts([post.pk])[0])
    lead = models.EventDossierClaim.objects.get(scope_key__startswith="github_repo_lead:", event_dossier_source__post=post)
    job = acquisition.queue_github_repository(lead.pk)
    requests = []
    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=repo)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = acquisition.execute_github_repository(job.pk, client=client)
    observation = models.CollectionObservation.objects.get(run_id=result["run_id"])
    assert observation.product_id is None and observation.mapping_id is None
    scope = observation.run.scopes.get(scope_kind="release_integration")
    assert scope.outcome == "pending" and scope.raw_count == 0
    request_state("running")
    result = recover(job)
    observation.refresh_from_db()
    assert result["provider_calls"] == 0 and observation.mapping_id == mapping.pk
    assert observation.product_id == subject.product.pk and len(requests) == 1


def test_stopped_identity_does_not_starve_new_collection_jobs(control):
    for name in ('BlockedA', 'BlockedB', 'BlockedC'):
        job, scope, _ = captured_job(name=name)
        assert scope.outcome == 'pending'
    post = models.Post.objects.create(tweet_id='new-unblocked-capture', text='Announcing https://huggingface.co/lab/NewModel')
    dossier, _, _ = record_release_report(post=post, record={'model_name':'NewModel', 'source_url':'https://huggingface.co/lab/NewModel'},
        release_identity='new-unblocked-capture', observed_name='NewModel', source_url='https://huggingface.co/lab/NewModel',
        maturity_code='unknown', release_value=None, release_precision='unknown', extraction_version='test')
    claim = models.EventDossierClaim.objects.get(event_dossier_source__event_dossier=dossier, claim_kind_reference__code='release_report')
    job = acquisition.queue_hf_name_search(claim.pk)
    requests = []
    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={'id':'lab/NewModel'})
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = acquisition.drain_due_hf_acquisitions(client=client, execute=True, limit=3)
    assert any(row['job_id'] == str(job.pk) and row['outcome'] == 'found' for row in result['jobs'])
    assert len(requests) == 1


@pytest.mark.parametrize('excluded_first', [False, True])
def test_running_recovery_gives_saved_integration_and_new_capture_each_a_turn(control, excluded_first):
    if excluded_first:
        from core.product_release_pipeline import record_intake_decision
        excluded, excluded_scope, _ = captured_job(name='ExcludedIntegration')
        excluded_scope.retry_at = timezone.now() - timedelta(seconds=1)
        excluded_scope.save(update_fields=['retry_at'])
        linked = excluded.dossier_claim_links.select_related('claim__event_dossier_source').first().claim
        record_intake_decision(linked.event_dossier_source.event_dossier_id, claim_id=linked.pk,
                               outcome='non_release', actor='fixture', reason='not a release')
    old, scope, _ = captured_job(name='NeedsIntegration')
    new_ids = []
    for number in range(3):
        name = f'FreshModel{number}'
        post = models.Post.objects.create(tweet_id=f'fair-{number}', text=f'Announcing https://huggingface.co/lab/{name}')
        dossier, _, _ = record_release_report(post=post, record={'model_name':name, 'source_url':f'https://huggingface.co/lab/{name}'},
            release_identity=f'fair-{number}', observed_name=name, source_url=f'https://huggingface.co/lab/{name}',
            maturity_code='unknown', release_value=None, release_precision='unknown', extraction_version='test')
        claim = models.EventDossierClaim.objects.get(event_dossier_source__event_dossier=dossier, claim_kind_reference__code='release_report')
        new_ids.append(str(acquisition.queue_hf_name_search(claim.pk).pk))
    request_state('running')
    requests = []
    def respond(request):
        requests.append(request)
        repo = request.url.path.removeprefix('/api/models/')
        return httpx.Response(200, json={'id': repo})
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = acquisition.drain_due_hf_acquisitions(client=client, execute=True, limit=3)
    assert any(row['job_id'] == str(old.pk) and row['integration']['status'] == 'complete' for row in result['jobs'])
    assert any(row['job_id'] in new_ids and row['outcome'] == 'found' for row in result['jobs'])
    assert requests


def test_github_owner_capture_waits_for_identity_resume(control):
    from core.product_release_github_owner import execute_owner
    from core.product_release_pipeline import persist_source
    from core.product_release_sources import stored_posts

    request_state('running')
    post = models.Post.objects.create(tweet_id='github-owner-control', author_handle='example_ai',
        text='We released Example Agent today. https://github.com/Example/Example-Agent')
    persist_source(stored_posts([post.pk])[0])
    lead = models.EventDossierClaim.objects.get(scope_key__startswith='github_repo_lead:', event_dossier_source__post=post)
    job = acquisition.queue_github_repository(lead.pk)
    calls = []
    def respond(request):
        calls.append(request)
        if request.url.path.startswith('/repos/'):
            return httpx.Response(200, json={'id':123, 'full_name':'Example/Example-Agent', 'private':False,
                                             'owner':{'id':12, 'login':'Example'}})
        return httpx.Response(200, json={'id':12, 'login':'Example', 'twitter_username':'example_ai'})
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert acquisition.execute_github_repository(job.pk, client=client)['outcome'] == 'found'
        owner_job = models.CollectionJob.objects.get(targets__target_role='publisher_profile')
        request_state('stopped')
        assert execute_owner(owner_job.pk, client=client)['outcome'] == 'found'
    observation = models.CollectionObservation.objects.get(projection_kind='github-release-exact-v1')
    assert observation.product_id is None
    scope = models.CollectionScopeRun.objects.get(run__job=owner_job, scope_kind='release_integration')
    assert scope.outcome == 'pending' and scope.raw_count == 0
    request_state('running')
    recovered = recover(owner_job)
    observation.refresh_from_db()
    assert recovered['provider_calls'] == 0 and observation.product_id is not None
    assert len(calls) == 2


def test_regular_release_worker_services_due_chart_metrics_without_new_releases(monkeypatch, settings):
    from core import release_chart_collection
    from monitor import pulse_processing
    from monitor.tasks import recover_due_product_releases

    calls = []
    def collect(*, client, max_seconds, confirm_identities):
        assert confirm_identities is True
        calls.append(max_seconds)
        return {"status": "checked", "requests": 2}
    monkeypatch.setattr(release_chart_collection, "collect_due_release_metrics", collect)
    monkeypatch.setattr(pulse_processing, "process_saved_findings", lambda: {"status": "running", "processed": 0})
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    assert recover_due_product_releases()["status"] == "disabled"
    assert calls == []
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    result = recover_due_product_releases()
    assert result["chart_metrics"]["requests"] == result["provider_calls"] == 2
    assert len(calls) == 1 and 0 < calls[0] <= 10

    from celery.exceptions import SoftTimeLimitExceeded

    def stop_at_deadline(**kwargs):
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(release_chart_collection, "collect_due_release_metrics", stop_at_deadline)
    with pytest.raises(SoftTimeLimitExceeded):
        recover_due_product_releases()


def test_release_worker_wakes_again_for_remaining_fresh_measurements(monkeypatch, settings):
    from core import product_release_acquisition, release_chart_collection
    from monitor import pulse_processing
    from monitor.tasks import recover_due_product_releases

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    wakes = []
    remaining = [True, False]

    def collect(*, client, max_seconds, confirm_identities):
        return {"status": "checked", "requests": 1, "fresh_due_remaining": remaining.pop(0)}

    monkeypatch.setattr(pulse_processing, "process_saved_findings", lambda: {"status": "running"})
    monkeypatch.setattr(product_release_acquisition, "dispatch_due_recovery", lambda: wakes.append(True))
    monkeypatch.setattr(release_chart_collection, "collect_due_release_metrics", collect)
    assert recover_due_product_releases()["chart_metrics"]["fresh_due_remaining"]
    assert not recover_due_product_releases()["chart_metrics"]["fresh_due_remaining"]
    assert wakes == [True]


def test_release_worker_schedules_transport_retry_at_recorded_time(monkeypatch, settings):
    from datetime import UTC, datetime, timedelta

    from django.utils import timezone

    from core import product_release_acquisition, release_chart_collection
    from monitor import pulse_processing
    from monitor.tasks import recover_due_product_releases

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    now = datetime(2026, 11, 30, 13, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    wakes = []
    monkeypatch.setattr(pulse_processing, "process_saved_findings", lambda: {"status": "running"})
    monkeypatch.setattr(
        release_chart_collection, "collect_due_release_metrics",
        lambda **kwargs: {"requests": 1, "fresh_retry_at": (now + timedelta(seconds=30)).isoformat()},
    )
    monkeypatch.setattr(
        product_release_acquisition, "dispatch_due_recovery",
        lambda *, countdown=None: wakes.append(countdown),
    )
    assert recover_due_product_releases()["provider_calls"] == 1
    assert wakes == [30]


@pytest.mark.parametrize("available_on_retry", [True, False])
def test_release_worker_follows_up_on_identity_contention(monkeypatch, settings, available_on_retry):
    from core import release_chart_collection
    from monitor.tasks import recover_due_product_releases

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    statuses = ["busy"]
    wakes = []
    collections = []

    monkeypatch.setattr(pulse_processing, "process_saved_findings", lambda: {"status": statuses[-1]})
    monkeypatch.setattr(recover_due_product_releases, "apply_async", lambda **options: wakes.append(options))
    monkeypatch.setattr(
        release_chart_collection, "collect_due_release_metrics",
        lambda **options: collections.append(options) or {"status": "checked", "requests": 0},
    )

    assert recover_due_product_releases.run()["chart_metrics"] == {"status": "deferred", "requests": 0}
    assert len(wakes) == 1
    if available_on_retry:
        statuses.append("running")
        assert recover_due_product_releases.run(**wakes.pop()["kwargs"])["chart_metrics"]["status"] == "checked"
        assert len(collections) == 1
    else:
        delays = []
        while wakes:
            assert len(wakes) == 1
            wake = wakes.pop()
            delays.append(wake["countdown"])
            assert len(delays) <= 3
            assert recover_due_product_releases.run(**wake["kwargs"])["chart_metrics"]["status"] == "deferred"
        assert delays == [5, 15, 30]
        assert not collections
    assert not wakes


def test_release_worker_bounds_retries_for_skipped_fresh_publishers(monkeypatch, settings):
    from core import release_chart_collection
    from monitor.tasks import recover_due_product_releases

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    monkeypatch.setattr(pulse_processing, "process_saved_findings", lambda: {"status": "running"})
    monkeypatch.setattr(
        release_chart_collection, "collect_due_release_metrics",
        lambda **kwargs: {"fresh_publisher_deferred": True, "requests": 0},
    )
    wakes = []
    monkeypatch.setattr(recover_due_product_releases, "apply_async", lambda **options: wakes.append(options))
    kwargs = {}
    for delay in (5, 15, 30):
        recover_due_product_releases.run(**kwargs)
        wake, = wakes
        assert wake["countdown"] == delay
        kwargs = wake["kwargs"]
        wakes.clear()
    recover_due_product_releases.run(**kwargs)
    assert not wakes


def test_acquisition_wakes_saved_integration_after_real_lock_contention(control, monkeypatch, settings):
    from monitor.tasks import acquire_product_release, recover_due_product_releases

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    request_state("running")
    job = queued_capture_job("Model4")
    wakes, requests = [], []
    entered, finished = Event(), Event()
    real_client = httpx.Client

    def respond(request):
        requests.append(request.url)
        assert requests.count(request.url) == 1, "saved integration should reuse the exact provider response"
        return httpx.Response(200, json={"id": "lab/Model4"})

    def hold_identity():
        try:
            with pulse_processing.identity_application() as boundary:
                assert boundary.status == "running"
                entered.set()
                assert finished.wait(10)
        finally:
            connections.close_all()

    monkeypatch.setattr(httpx, "Client", lambda **options: real_client(
        transport=httpx.MockTransport(respond), **options,
    ))
    monkeypatch.setattr(recover_due_product_releases, "apply_async", lambda **options: wakes.append(options))

    with ThreadPoolExecutor(max_workers=1) as pool:
        holder = pool.submit(hold_identity)
        try:
            assert entered.wait(10)
            result = acquire_product_release.run(job_id=str(job.pk))
        finally:
            finished.set()
        holder.result(timeout=10)

    assert result["jobs"][0]["integration"]["status"] == "busy"
    assert result["provider_calls"] == 1
    job.refresh_from_db()
    scope = job.last_success.scopes.get(scope_kind="release_integration")
    assert scope.outcome == "pending"
    assert len(wakes) == 1
    resumed = recover_due_product_releases.run(**wakes.pop()["kwargs"])
    integration = next(row for row in resumed["jobs"] if row["job_id"] == str(job.pk))
    assert integration["integration"]["status"] == "complete"
    assert integration["physical_requests"] == 0
    assert sum("blobs" in url.params for url in requests) == 1
    assert models.Product.objects.get().repo_id == "lab/Model4"
    scope.refresh_from_db()
    assert scope.outcome == "complete"


def test_ordinary_recovery_advances_recent_saved_integration_alongside_backlog(control):
    for index in range(2):
        old, _, _ = captured_job(name=f"Older{index}")
        models.Post.objects.filter(pk=f"capture-Older{index}").update(
            fetched_at=timezone.now() - timedelta(hours=1),
        )
        if index == 0:
            first_old = old
    recent, recent_scope, _ = captured_job(name="Recent")
    new = queued_capture_job("New")
    request_state("running")
    requested = []

    def respond(request):
        requested.append(request.url.path)
        return httpx.Response(200, json={"id": request.url.path.removeprefix("/api/models/")})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        recovered = acquisition.drain_due_hf_acquisitions(client=client, limit=3, execute=True)

    by_job = {row["job_id"]: row for row in recovered["jobs"]}
    assert set(by_job) == {str(job.pk) for job in (recent, first_old, new)}
    assert by_job[str(recent.pk)]["physical_requests"] == 0
    recent_scope.refresh_from_db()
    assert recent_scope.outcome == "complete"
    assert requested == ["/api/models/lab/New"]


def test_expired_last_acquisition_attempt_does_not_abort_other_due_work(control):
    from core.collection_state import claim_job

    request_state("running")
    exhausted = queued_capture_job("Exhausted")
    now = timezone.now()
    for minutes in (60, 30, 5):
        claim_job(exhausted.pk, typed=True, manual_authorized=True, now=now - timedelta(minutes=minutes))
    ready = queued_capture_job("StillDue")
    requests = []

    def respond(request):
        requests.append(request.url.path)
        return httpx.Response(200, json={"id": "lab/StillDue"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = acquisition.drain_due_hf_acquisitions(client=client, limit=2, execute=True)
    assert result["jobs"][0]["job_id"] == str(exhausted.pk)
    assert result["jobs"][0]["outcome"] == "retry_limit"
    assert requests == ["/api/models/lab/StillDue"]
    exhausted.refresh_from_db()
    assert exhausted.state == "paused"
    ready.refresh_from_db()
    assert ready.last_success_id is not None


def test_recovery_processes_the_new_source_and_keeps_scope_on_actionable_progress(monkeypatch, settings):
    from uuid import uuid4

    from core import product_release_acquisition, release_chart_collection
    from monitor import pulse_processing
    from monitor.tasks import recover_due_product_releases

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    ids = [str(uuid4()), str(uuid4())]
    monkeypatch.setattr(pulse_processing, "process_saved_findings", lambda: {"status": "running"})
    selected = []
    wakes = []

    def collect(*, client, max_seconds, confirm_identities, dossier_ids):
        assert 0 < max_seconds <= 10 and confirm_identities
        selected.append(dossier_ids)
        return {"requests": 1, "fresh_publisher_progress": True}

    monkeypatch.setattr(release_chart_collection, "collect_due_release_metrics", collect)
    monkeypatch.setattr(product_release_acquisition, "dispatch_due_recovery", lambda **kwargs: wakes.append(kwargs))
    recover_due_product_releases(dossier_ids=ids)
    assert selected == [ids]
    assert wakes == [{"dossier_ids": ids}]

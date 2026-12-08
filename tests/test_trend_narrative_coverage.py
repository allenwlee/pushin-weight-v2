"""TrendNarrative coverage is measured from stored classified brand posts."""

from datetime import UTC, datetime, timedelta

import pytest

from core.models import Account, Brand, Post, PostBrand
from monitor import trend_narrative_coverage as coverage

AS_OF = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)
OBSERVED = AS_OF + timedelta(minutes=10)


@pytest.mark.parametrize(
    ("days", "allowance_minutes"),
    [(1, 72), (3, 216), (7, 504), (30, 2160), (90, 3024), (365, 6984)],
)
def test_missing_time_allowance_uses_duration(days, allowance_minutes):
    assert coverage.missing_time_allowance(timedelta(days=days)) == timedelta(
        minutes=allowance_minutes
    )


def test_closed_fifteen_minute_boundary():
    assert coverage.closed_fifteen_minute_boundary(
        datetime(2026, 12, 8, 7, 14, 59, tzinfo=UTC)
    ) == datetime(2026, 12, 8, 7, 0, tzinfo=UTC)
    assert coverage.closed_fifteen_minute_boundary(
        datetime(2026, 12, 8, 7, 15, 0, tzinfo=UTC)
    ) == datetime(2026, 12, 8, 7, 15, tzinfo=UTC)


def _seed_bucket_posts(
    brand: Brand,
    author: Account,
    timestamps: list[datetime],
    *,
    fetched_at: datetime,
    prefix: str,
) -> None:
    posts = [
        Post(tweet_id=f"{prefix}-{idx}", author=author, created_at=ts, text=f"{brand.nickname} post {idx}")
        for idx, ts in enumerate(timestamps)
    ]
    Post.objects.bulk_create(posts)
    PostBrand.objects.bulk_create([PostBrand(post=post, brand=brand) for post in posts])
    Post.objects.filter(pk__in=[post.pk for post in posts]).update(fetched_at=fetched_at)


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_post_volume_coverage_handles_full_quiet_new_unseen_and_outage_gaps():
    start = AS_OF - timedelta(days=1)
    middle = start + timedelta(hours=12)
    alpha = Brand.objects.create(nickname="cov-alpha")
    quiet = Brand.objects.create(nickname="cov-quiet")
    late = Brand.objects.create(nickname="cov-late")
    Brand.objects.create(nickname="cov-unseen")
    author = Account.objects.create(author_id="cov-author-1")

    # Alpha and quiet both existed before the window; alpha posts across all 96 15m bins.
    all_bins = [start + timedelta(minutes=15 * i + 2) for i in range(96)]
    _seed_bucket_posts(alpha, author, [start - timedelta(hours=1), *all_bins], fetched_at=AS_OF, prefix="a")
    _seed_bucket_posts(quiet, author, [start - timedelta(hours=2)], fetched_at=AS_OF, prefix="q")
    _seed_bucket_posts(late, author, [middle + timedelta(minutes=3)], fetched_at=AS_OF, prefix="l")

    result = coverage.brand_window_coverage(
        ["cov-alpha", "cov-quiet", "cov-late", "cov-unseen"],
        facts_as_of=AS_OF,
        observed_at=OBSERVED,
        window_days=1,
    )
    assert result["cov-alpha"] == {
        "state": "sufficient",
        "reason": "covered",
        "known_backlog_overlap": False,
        "covered_intervals": ((start, AS_OF),),
        "missing_microseconds": 0,
        "expected_microseconds": 86_400_000_000,
        "allows_window_direction": True,
    }
    # Quiet brand was already tracked before the window and collection ran all 24h.
    assert result["cov-quiet"]["state"] == "sufficient"
    assert result["cov-quiet"]["covered_intervals"] == ((start, AS_OF),)
    # Newly appearing brand is only covered from its earliest classified bucket onward.
    assert result["cov-late"]["state"] == "partial"
    assert result["cov-late"]["covered_intervals"] == ((middle, AS_OF),)
    assert result["cov-late"]["missing_microseconds"] * 2 == result["cov-late"]["expected_microseconds"]
    assert not result["cov-late"]["allows_window_direction"]
    # Brand with zero classified posts anywhere stays mostly_missing.
    assert result["cov-unseen"]["state"] == "insufficient"
    assert result["cov-unseen"]["reason"] == "mostly_missing"
    assert result["cov-unseen"]["covered_intervals"] == ()

    # Remove 3 hours of posts site-wide (a real harvest outage) -> partial for tracked brands.
    gap_start = start + timedelta(hours=6)
    gap_end = gap_start + timedelta(hours=3)
    Post.objects.filter(created_at__gte=gap_start, created_at__lt=gap_end).delete()
    outage = coverage.brand_window_coverage(
        ["cov-alpha", "cov-quiet"],
        facts_as_of=AS_OF,
        observed_at=OBSERVED,
        window_days=1,
    )
    assert outage["cov-alpha"]["state"] == "partial"
    assert outage["cov-alpha"]["reason"] == "partial_coverage"
    assert outage["cov-alpha"]["covered_intervals"] == ((start, gap_start), (gap_end, AS_OF))
    assert outage["cov-alpha"]["missing_microseconds"] == 10_800_000_000
    assert not outage["cov-alpha"]["allows_window_direction"]
    assert outage["cov-quiet"]["covered_intervals"] == ((start, gap_start), (gap_end, AS_OF))


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_half_window_stop_uses_unrounded_missing_share():
    start = AS_OF - timedelta(days=1)
    alpha = Brand.objects.create(nickname="half-alpha")
    beta = Brand.objects.create(nickname="half-beta")
    author = Account.objects.create(author_id="half-author")

    # Site collected all 96 bins; alpha started at exactly 12h (50% missing),
    # beta started 15m later (51.04% missing -> >50% stop).
    all_bins = [start + timedelta(minutes=15 * i + 1) for i in range(96)]
    site = Brand.objects.create(nickname="half-site")
    _seed_bucket_posts(site, author, all_bins, fetched_at=AS_OF, prefix="s")
    _seed_bucket_posts(alpha, author, [start + timedelta(hours=12, minutes=1)], fetched_at=AS_OF, prefix="ha")
    _seed_bucket_posts(beta, author, [start + timedelta(hours=12, minutes=16)], fetched_at=AS_OF, prefix="hb")

    result = coverage.brand_window_coverage(
        ["half-site", "half-alpha", "half-beta"], facts_as_of=AS_OF, observed_at=OBSERVED, window_days=1
    )
    assert result["half-alpha"]["state"] == "partial"
    assert result["half-alpha"]["missing_microseconds"] * 2 == result["half-alpha"]["expected_microseconds"]
    assert result["half-beta"]["state"] == "insufficient"
    assert result["half-beta"]["reason"] == "mostly_missing"
    assert result["half-beta"]["missing_microseconds"] * 2 > result["half-beta"]["expected_microseconds"]


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_observed_at_cutoff_excludes_future_fetches_until_reconciled():
    start = AS_OF - timedelta(days=1)
    gap_start = start + timedelta(hours=7)
    gap_end = gap_start + timedelta(hours=1)
    alpha = Brand.objects.create(nickname="obs-alpha")
    author = Account.objects.create(author_id="obs-author")

    before_and_after = [
        start + timedelta(minutes=15 * i + 1)
        for i in range(96)
        if not (gap_start <= start + timedelta(minutes=15 * i) < gap_end)
    ]
    in_gap = [gap_start + timedelta(minutes=15 * i + 1) for i in range(4)]
    _seed_bucket_posts(alpha, author, [start - timedelta(hours=1), *before_and_after], fetched_at=AS_OF, prefix="oa")
    settled = OBSERVED + timedelta(minutes=1)
    _seed_bucket_posts(alpha, author, in_gap, fetched_at=settled, prefix="og")

    at_observed = coverage.brand_window_coverage(
        ["obs-alpha"], facts_as_of=AS_OF, observed_at=OBSERVED, window_days=1
    )["obs-alpha"]
    at_settled = coverage.brand_window_coverage(
        ["obs-alpha"], facts_as_of=AS_OF, observed_at=settled, window_days=1
    )["obs-alpha"]

    assert at_observed["state"] == "partial"
    assert at_observed["covered_intervals"] == ((start, gap_start), (gap_end, AS_OF))
    assert at_settled["state"] == "sufficient"
    assert at_settled["covered_intervals"] == ((start, AS_OF),)


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_latest_trend_facts_cutoff_ignores_sentinel_and_future_fetches():
    assert coverage.latest_trend_facts_cutoff(OBSERVED) is None

    alpha = Brand.objects.create(nickname="cut-alpha")
    sentinel = Brand.objects.create(nickname="cut-sentinel", is_sentinel=True)
    author = Account.objects.create(author_id="cut-author")

    # Sentinel post alone must not establish a cutoff.
    _seed_bucket_posts(sentinel, author, [AS_OF + timedelta(minutes=2)], fetched_at=OBSERVED, prefix="cs")
    assert coverage.latest_trend_facts_cutoff(OBSERVED) is None

    # Non-sentinel post at AS_OF + 4m establishes 12:00 UTC; later 12:17 post fetched after OBSERVED waits.
    _seed_bucket_posts(alpha, author, [AS_OF + timedelta(minutes=4)], fetched_at=OBSERVED, prefix="ca1")
    later_obs = OBSERVED + timedelta(minutes=10)
    _seed_bucket_posts(alpha, author, [AS_OF + timedelta(minutes=17)], fetched_at=later_obs, prefix="ca2")

    assert coverage.latest_trend_facts_cutoff(OBSERVED) == AS_OF
    assert coverage.latest_trend_facts_cutoff(later_obs) == AS_OF + timedelta(minutes=15)


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_monthly_direction_allowance_is_inclusive_and_annual_sporadic_posts_stay_missing():
    # Monthly 30d allowance is 36 hours (144 x 15m bins).
    start_30 = AS_OF - timedelta(days=30)
    alpha = Brand.objects.create(nickname="mo-alpha")
    beta = Brand.objects.create(nickname="mo-beta")
    site = Brand.objects.create(nickname="mo-site")
    author = Account.objects.create(author_id="mo-author")

    # Seed one post per 15m bucket for the last 30 days on site (2,880 bins).
    bins_30 = [start_30 + timedelta(minutes=15 * i + 1) for i in range(30 * 96)]
    _seed_bucket_posts(site, author, bins_30, fetched_at=AS_OF, prefix="m30")
    # Alpha starts exactly 36h into the 30d window -> within inclusive 5% allowance.
    _seed_bucket_posts(alpha, author, [start_30 + timedelta(hours=36, minutes=1)], fetched_at=AS_OF, prefix="ma")
    # Beta starts 36h 15m into the 30d window -> exceeds 5% allowance.
    _seed_bucket_posts(beta, author, [start_30 + timedelta(hours=36, minutes=16)], fetched_at=AS_OF, prefix="mb")

    monthly = coverage.brand_window_coverage(
        ["mo-site", "mo-alpha", "mo-beta"], facts_as_of=AS_OF, observed_at=OBSERVED, window_days=30
    )
    assert monthly["mo-alpha"]["state"] == "partial"
    assert monthly["mo-alpha"]["allows_window_direction"]
    assert monthly["mo-beta"]["state"] == "partial"
    assert not monthly["mo-beta"]["allows_window_direction"]

    # On 365d, 30 days of dense posts + 200 sporadic single posts across earlier days
    # still leaves >50% of 15-minute bins missing (never inflated to full calendar days).
    sporadic = [AS_OF - timedelta(days=35 + d) for d in range(200)]
    _seed_bucket_posts(site, author, sporadic, fetched_at=AS_OF, prefix="sp")
    _seed_bucket_posts(alpha, author, [AS_OF - timedelta(days=364)], fetched_at=AS_OF, prefix="aa")
    annual = coverage.brand_window_coverage(
        ["mo-site", "mo-alpha"], facts_as_of=AS_OF, observed_at=OBSERVED, window_days=365
    )["mo-alpha"]
    assert annual["state"] == "insufficient"
    assert annual["reason"] == "mostly_missing"
    assert not annual["allows_window_direction"]


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_home_brand_time_counts_coverage_matches_raw_posts_and_respects_observed_at():
    from monitor.home_count_summary import refresh_home_counts

    as_of = datetime(2026, 12, 8, 6, 0, tzinfo=UTC)
    observed = as_of + timedelta(minutes=10)
    start = as_of - timedelta(days=1)
    gap_start = start + timedelta(hours=4)
    gap_end = gap_start + timedelta(hours=2)

    alpha = Brand.objects.create(nickname="mv-cov-alpha")
    author = Account.objects.create(author_id="mv-cov-author")
    timestamps = [
        start + timedelta(minutes=15 * i + 2)
        for i in range(96)
        if not (gap_start <= start + timedelta(minutes=15 * i) < gap_end)
    ]
    _seed_bucket_posts(alpha, author, [start - timedelta(hours=2), *timestamps], fetched_at=as_of, prefix="mvc")
    # Also add a post inside the gap fetched AFTER observed_at -> must stay excluded even after MV refresh.
    late_in_gap = [gap_start + timedelta(minutes=15 * i + 2) for i in range(8)]
    _seed_bucket_posts(alpha, author, late_in_gap, fetched_at=observed + timedelta(minutes=5), prefix="mvg")

    raw_result = coverage.brand_window_coverage(
        ["mv-cov-alpha"], facts_as_of=as_of, observed_at=observed, window_days=1
    )["mv-cov-alpha"]
    refresh_home_counts()
    mv_result = coverage.brand_window_coverage(
        ["mv-cov-alpha"], facts_as_of=as_of, observed_at=observed, window_days=1
    )["mv-cov-alpha"]

    assert mv_result == raw_result
    assert mv_result["state"] == "partial"
    assert mv_result["covered_intervals"] == ((start, gap_start), (gap_end, as_of))

    after_reconciled = coverage.brand_window_coverage(
        ["mv-cov-alpha"],
        facts_as_of=as_of,
        observed_at=observed + timedelta(minutes=5),
        window_days=1,
    )["mv-cov-alpha"]
    assert after_reconciled["state"] == "sufficient"
    assert after_reconciled["covered_intervals"] == ((start, as_of),)

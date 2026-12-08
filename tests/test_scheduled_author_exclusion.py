"""The scheduled collector sends no author-exclusion operators."""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_scheduled_provider_requests_allow_all_authors(monkeypatch):
    """Policy → scheduled runner → concrete client → captured HTTP request."""
    from monitor.cycle import CycleRunner
    from x_monitor import x_client
    from x_monitor.config import load_config
    from tests.test_harvest_query_exhibit import CURRENT_QUERY_EXHIBIT, EXPECTED_PLANNER_CALL_ORDER
    from x_monitor.twitterapi_credentials import TwitterApiCredentialPurpose

    requests = []

    def fake_get(_self, path, params, **_kwargs):
        requests.append((path, dict(params)))
        return {"tweets": [], "has_next_page": False}

    monkeypatch.setattr(x_client.XClient, "_get", fake_get)

    cfg = load_config(REPO_ROOT / "config.yaml")
    runner = CycleRunner(cfg=cfg, cycle_kind="scheduled")
    calls = runner._plan_calls()
    assert runner.twitterapi_credential_purpose == TwitterApiCredentialPurpose.SCHEDULED
    client = x_client.XClient(api_key="fixture")
    window = (1_785_067_200, 1_785_067_260)
    for call in calls:
        items, outcome = runner._fetch_tweets(call, client, window=window)
        assert items == []
        assert outcome == "ok"

    assert tuple(call.call_id for call in calls) == EXPECTED_PLANNER_CALL_ORDER
    assert len(requests) == len(calls)
    for call, (path, params) in zip(calls, requests, strict=True):
        assert path == x_client.SEARCH_PATH
        assert params["queryType"] == "Latest"
        assert params["limit"] == cfg.search.max_per_page
        assert "-from:" not in params["query"]
        assert params["query"] == (
            CURRENT_QUERY_EXHIBIT[call.call_id] + " since_time:1785067200 until_time:1785067260"
        )
        assert len(params["query"].encode("utf-8")) <= 512

    manual_calls = CycleRunner(cfg=cfg, cycle_kind="manual")._plan_calls()
    assert all("-from:" not in call.query_string for call in manual_calls)

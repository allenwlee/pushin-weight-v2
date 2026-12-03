"""The provider-free job uses only its serving database and reader cache."""

from pathlib import Path

import yaml


def test_count_maintenance_has_only_owned_database_and_reader_cache_configuration():
    blueprint = yaml.safe_load(Path("render.yaml").read_text())
    name = "pushinweight-home-counts"
    jobs = [service for service in blueprint["services"] if service["name"] == name]
    assert len(jobs) == 1, "declare exactly one isolated count maintenance job"
    job = jobs[0]
    assert job["type"] == "cron"
    assert job["startCommand"] == "python manage.py refresh_home_counts"
    assert job["schedule"] == "7,22,37,52 * * * *"
    environment = {item["key"]: item for item in job["envVars"]}
    assert set(environment) == {
        "PYTHON_VERSION",
        "DEBUG",
        "X_MONITOR_DEPLOYMENT_ENVIRONMENT",
        "DATABASE_URL",
        "PW_SERVING_DATABASE_ROLE",
        "PREPARED_READER_CACHE_URL",
    }
    assert environment["DATABASE_URL"]["fromDatabase"]["name"] == "pushinweight-db-shadow"
    assert environment["PW_SERVING_DATABASE_ROLE"]["value"] == "pushinweight_web_serving"
    store_name = "pushinweight-prepared-readers"
    assert environment["PREPARED_READER_CACHE_URL"]["fromService"] == {
        "type": "keyvalue", "name": store_name, "property": "connectionString",
    }
    store = next(service for service in blueprint["services"] if service["name"] == store_name)
    assert store["ipAllowList"] == []
    assert store["maxmemoryPolicy"] == "noeviction"
    assert {service["name"] for service in blueprint["services"] if any(
        env.get("fromService", {}).get("name") == store_name for env in service.get("envVars", [])
    )} == {"pushinweight-web", name}


def test_schema_integration_does_not_provision_staging_count_maintenance():
    blueprint = yaml.safe_load(Path("render-staging.yaml").read_text())
    assert all(
        service["name"] != "pushinweight-staging-home-counts"
        and service.get("startCommand") != "python manage.py refresh_home_counts"
        for service in blueprint["services"]
    ), "staging count-cron provisioning is excluded from this delivery"


def test_homepage_regressions_run_for_direct_production_releases():
    workflow = yaml.safe_load(Path(".github/workflows/homepage-counts.yml").read_text())
    # PyYAML interprets the unquoted GitHub Actions key "on" as a boolean.
    triggers = workflow.get("on", workflow.get(True))
    assert triggers["push"]["branches"] == ["main"]
    assert triggers["push"]["paths"] == triggers["pull_request"]["paths"]
    assert {"x_monitor/**", "config/**", "config.yaml", "uv.lock", "bridgewright.yaml"} <= set(
        triggers["push"]["paths"]
    )
    assert "workflow_dispatch" in triggers

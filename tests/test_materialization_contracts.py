"""Structural bug-class contracts across every MaterializationDefinition.

Variant-analysis guardrail: when one dataset adopts online dirty-post tracking
to avoid unbounded live-scan fallbacks on historical edits, every sibling
dataset must either adopt it too or carry an explicit, reviewed exemption.
"""

from __future__ import annotations

import importlib
import pkgutil

import pytest
from django.db import connection

import core
import monitor
from core.materializations import MaterializationDefinition

# Explicit, reviewed temporary exemptions for online-refreshed materializations
# that do not yet track `online_dirty_ids_capability`.
#
# Removing an entry here turns the test RED until the dataset adopts
# `online_dirty_ids_capability`. Leaving a stale entry after adoption also fails.
EXPLICIT_DIRTY_IDS_EXEMPTIONS: dict[str, str] = {
    "home.brand_time_counts.v1": (
        "Tracked in C1 (2026-12-10): HOME_COUNTS omits online_dirty_ids_capability; "
        "remove this exemption as the red-before-fix pin when implementing C1."
    ),
}


def discover_materialization_definitions() -> list[tuple[str, MaterializationDefinition]]:
    """Walk core/ and monitor/ modules to collect every MaterializationDefinition."""
    found: dict[int, tuple[str, MaterializationDefinition]] = {}
    for package in (core, monitor):
        for module_info in pkgutil.walk_packages(
            package.__path__, prefix=f"{package.__name__}."
        ):
            name = module_info.name
            if ".migrations." in name or name.endswith(".migrations"):
                continue
            try:
                module = importlib.import_module(name)
            except Exception:
                continue
            for attr_name, value in vars(module).items():
                if isinstance(value, MaterializationDefinition):
                    found.setdefault(id(value), (f"{name}.{attr_name}", value))
    return sorted(found.values(), key=lambda item: item[1].dataset_key)


def test_every_online_materialization_has_dirty_ids_or_explicit_exemption():
    definitions = discover_materialization_definitions()
    assert definitions, "expected at least one MaterializationDefinition in core/ or monitor/"

    seen_keys: dict[str, str] = {}
    seen_relations: dict[str, str] = {}
    seen_locks: dict[int, str] = {}

    missing_dirty_ids: list[str] = []
    stale_exemptions: list[str] = []

    for qualname, spec in definitions:
        assert spec.dataset_key not in seen_keys, (
            f"duplicate dataset_key {spec.dataset_key!r}: {seen_keys[spec.dataset_key]} vs {qualname}"
        )
        seen_keys[spec.dataset_key] = qualname

        assert spec.relation not in seen_relations, (
            f"duplicate relation {spec.relation!r}: {seen_relations[spec.relation]} vs {qualname}"
        )
        seen_relations[spec.relation] = qualname

        # Note: HOME_SENTIMENT_V1/HOME_CLASSIFICATION intentionally share or derive
        # lock_id via dataclasses.replace(HOME_SENTIMENT, ...) when sharing the
        # refresh cadence; only validate lock_id is positive here.
        assert spec.lock_id > 0, f"{qualname} must declare a positive lock_id"
        seen_locks.setdefault(spec.lock_id, qualname)

        if not spec.online_refresh:
            continue

        if spec.online_dirty_ids_capability:
            if spec.dataset_key in EXPLICIT_DIRTY_IDS_EXEMPTIONS:
                stale_exemptions.append(
                    f"{spec.dataset_key} ({qualname}) now sets "
                    f"online_dirty_ids_capability={spec.online_dirty_ids_capability!r}; "
                    "remove it from EXPLICIT_DIRTY_IDS_EXEMPTIONS."
                )
        else:
            if spec.dataset_key not in EXPLICIT_DIRTY_IDS_EXEMPTIONS:
                missing_dirty_ids.append(
                    f"{spec.dataset_key} ({qualname}) has online_refresh=True without "
                    "online_dirty_ids_capability — historical post edits will collapse its "
                    "usable boundary to dirty_since and trigger unbounded live scans."
                )

    unknown_exemptions = sorted(set(EXPLICIT_DIRTY_IDS_EXEMPTIONS) - set(seen_keys))
    assert not unknown_exemptions, f"stale unknown exemptions: {unknown_exemptions}"
    assert not stale_exemptions, "\n".join(stale_exemptions)
    assert not missing_dirty_ids, "\n".join(missing_dirty_ids)


@pytest.mark.django_db
@pytest.mark.requires_postgres
def test_declared_materialization_capabilities_exist_in_postgres():
    definitions = discover_materialization_definitions()
    with connection.cursor() as cursor:
        for qualname, spec in definitions:
            for field_name in ("online_capability", "online_dirty_ids_capability"):
                capability = getattr(spec, field_name)
                if not capability:
                    continue
                cursor.execute(
                    "SELECT to_regprocedure(%s) IS NOT NULL",
                    [f"{capability}()"],
                )
                assert cursor.fetchone()[0], (
                    f"{qualname} declares {field_name}={capability!r}, "
                    f"but PostgreSQL function {capability}() does not exist."
                )

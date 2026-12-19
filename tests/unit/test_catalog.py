# SPDX-FileCopyrightText: 2025-2026 Contributors to the MeteoForge project
# SPDX-License-Identifier: MPL-2.0
"""Tests for named gridpoint catalogs."""

import pytest

from meteoforge.spatial_temporal.catalog import (
    LocationResolution,
    NamedLocationCatalog,
    ResolutionStatus,
)
from meteoforge.spatial_temporal.geography import GridPoint, TolerancePolicy


def test_catalog_adds_one_entry_per_coordinate_with_casefolded_aliases() -> None:
    catalog = NamedLocationCatalog()
    point = GridPoint(0, 0)
    entry = catalog.add_gridpoint(point, ["Downtown", "City Center"])
    updated = catalog.add_gridpoint(GridPoint(0, 0), ["Central"])

    assert updated.id == entry.id
    assert updated.names == ("Downtown", "City Center", "Central")
    assert catalog.find_by_name("  cItY cEnTeR ") == updated
    assert len(catalog.entries) == 1


def test_catalog_rejects_reusing_a_name_for_another_coordinate() -> None:
    catalog = NamedLocationCatalog()
    catalog.add_gridpoint(GridPoint(0, 0), ["Harbor"])

    with pytest.raises(ValueError, match="different coordinate"):
        catalog.add_gridpoint(GridPoint(1, 1), [" harbor "])


def test_resolution_reports_no_match_and_default_ambiguity() -> None:
    catalog = NamedLocationCatalog()
    catalog.add_gridpoint(GridPoint(0, 0), ["West"])
    catalog.add_gridpoint(GridPoint(0.0001, 0), ["East"])

    no_match = catalog.resolve(GridPoint(1, 1))
    ambiguous = catalog.resolve(GridPoint(0.00005, 0))

    assert no_match.status is ResolutionStatus.NO_MATCH
    assert ambiguous.status is ResolutionStatus.AMBIGUOUS
    assert len(ambiguous.entries) == 2


def test_nearest_resolution_selects_closest_and_reports_ties() -> None:
    catalog = NamedLocationCatalog()
    catalog.add_gridpoint(GridPoint(0, 0), ["West"])
    catalog.add_gridpoint(GridPoint(0.0001, 0), ["East"])

    closest = catalog.resolve(GridPoint(0.00002, 0), nearest=True)
    tied = catalog.resolve(GridPoint(0.00005, 0), nearest=True)

    assert closest.status is ResolutionStatus.MATCH
    assert closest.entry is not None
    assert closest.entry.names == ("West",)
    assert tied.status is ResolutionStatus.AMBIGUOUS
    assert len(tied.entries) == 2


def test_gridpoint_to_named_forwards_to_catalog_resolution() -> None:
    catalog = NamedLocationCatalog()
    entry = catalog.add_gridpoint(GridPoint(5, 6), ["Sample"])

    resolution = GridPoint(5, 6).to_named(catalog)

    assert resolution.status is ResolutionStatus.MATCH
    assert resolution.entry == entry


def test_find_nearest_enforces_point_search_limit() -> None:
    catalog = NamedLocationCatalog()
    catalog.add_gridpoint(GridPoint(0.1, 0), ["Nearby"])
    catalog.add_gridpoint(GridPoint(0.3, 0), ["Too Far"])

    result = catalog.find_nearest(GridPoint(0, 0))

    assert isinstance(result, LocationResolution)
    assert result.status is ResolutionStatus.MATCH
    assert result.entry is not None
    assert result.entry.names == ("Nearby",)
    assert result.max_distance_m == 20_000


def test_catalog_uses_shared_tolerance_policy_and_operation_override() -> None:
    policy = TolerancePolicy(5)
    catalog = NamedLocationCatalog(policy)
    catalog.add_gridpoint(GridPoint(0.0001, 0), ["Nearby"])

    assert catalog.resolve(GridPoint(0, 0)).status is ResolutionStatus.NO_MATCH
    assert catalog.resolve(GridPoint(0, 0), tolerance_m=12).status is ResolutionStatus.MATCH

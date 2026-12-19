# SPDX-FileCopyrightText: 2025-2026 Contributors to the MeteoForge project
# SPDX-License-Identifier: MPL-2.0
"""Tests for geodesic spatial locations."""

import pytest
from pyproj import CRS
from shapely.geometry import MultiPolygon, Polygon

from meteoforge.spatial_temporal.geography import (
    DEFAULT_TOLERANCE_METERS,
    Area,
    AreaResult,
    GridPoint,
    SpatialError,
    TolerancePolicy,
    match_points,
    normalize_crs,
)


def test_gridpoint_preserves_source_and_uses_geodesic_distance() -> None:
    point = GridPoint(0, 0)
    transformed = point.to_crs("EPSG:3857")

    assert point.x == 0
    assert point.crs == CRS.from_epsg(4326)
    assert transformed.crs == CRS.from_epsg(3857)
    assert point.matches(GridPoint(0.0003, 0))
    assert not point.matches(GridPoint(0.0005, 0))
    assert DEFAULT_TOLERANCE_METERS == 40
    assert point.coordinate_order == ("longitude", "latitude")
    assert point.bounding_box.as_tuple == (0, 0, 0, 0)


def test_tolerance_policy_is_shared_and_operations_can_override_it() -> None:
    policy = TolerancePolicy(10)
    point = GridPoint(0, 0, tolerance_policy=policy)
    nearby = GridPoint(0.0001, 0)

    assert not point.matches(nearby)
    assert point.matches(nearby, tolerance_m=12)
    policy.default_m = 12
    assert point.matches(nearby)
    assert not point.matches(nearby, tolerance_m=5)


def test_crs_accepts_epsg_wkt_and_proj_inputs() -> None:
    epsg = CRS.from_epsg(4326)

    assert normalize_crs(4326) == epsg
    assert normalize_crs(epsg.to_wkt()) == epsg
    assert normalize_crs("+proj=longlat +datum=WGS84 +no_defs +type=crs").is_geographic


def test_area_validates_input_and_includes_tolerant_boundaries() -> None:
    area = Area.from_coordinates(
        [(0, 0), (1, 0), (1, 1), (0, 1)],
        4326,
    )
    boundary = GridPoint(0.5, 1)
    just_outside = GridPoint(0.5, 1.00005)

    assert area.contains(boundary, tolerance_m=0)
    assert area.contains(just_outside, tolerance_m=10)
    assert not area.contains(just_outside, tolerance_m=1)
    assert area.summary["crs"] == "EPSG:4326"


def test_area_containment_applies_tolerance_to_the_whole_candidate_area() -> None:
    outer = Area.from_coordinates([(0, 0), (1, 0), (1, 1), (0, 1)], 4326)
    nearby = Area.from_coordinates(
        [(0.2, 0.2), (0.8, 0.2), (0.8, 1.00005), (0.2, 1.00005)],
        4326,
    )
    outside_tolerance = Area.from_coordinates(
        [(0.2, 0.2), (0.8, 0.2), (0.8, 1.0002), (0.2, 1.0002)],
        4326,
    )

    assert outer.contains(nearby, tolerance_m=10)
    assert not outer.contains(outside_tolerance, tolerance_m=10)


def test_area_rejects_holes_and_invalid_rings() -> None:
    with pytest.raises(SpatialError, match="holes"):
        Area(
            Polygon(
                [(0, 0), (2, 0), (2, 2), (0, 2)],
                holes=[[(0.5, 0.5), (1.5, 0.5), (1.5, 1.5), (0.5, 1.5)]],
            ),
            4326,
        )
    with pytest.raises(SpatialError, match="valid"):
        Area.from_coordinates(
            [(0, 0), (1, 1), (0, 1), (1, 0)],
            4326,
        )


def test_gridpoint_rejects_coordinates_outside_crs_area_of_use() -> None:
    with pytest.raises(SpatialError, match="area of use"):
        GridPoint(0, 0, 32631)


@pytest.mark.parametrize("crs", [4326, "OGC:CRS84"])
def test_antimeridian_area_has_wrapped_bounds_and_contains_nearby_point(
    crs: int | str,
) -> None:
    area = Area.from_coordinates(
        [(179, -1), (-179, -1), (-179, 1), (179, 1)],
        crs,
    )

    bounds = area.bounding_box
    assert bounds.wraps_antimeridian
    assert bounds.min_x > bounds.max_x
    assert area.contains(GridPoint(180, 0), tolerance_m=0)


def test_area_intersection_and_difference_preserve_left_crs() -> None:
    left = Area.from_coordinates([(0, 0), (1, 0), (1, 1), (0, 1)], 4326)
    right = Area.from_coordinates([(0.5, 0), (1.5, 0), (1.5, 1), (0.5, 1)], 4326)

    overlap = left.intersection(right)
    remainder = left.difference(right)

    assert isinstance(overlap, AreaResult)
    assert overlap.crs == left.crs
    assert not overlap.geometry.is_empty
    assert remainder.crs == left.crs
    assert not remainder.geometry.is_empty
    assert overlap.contains(GridPoint(0.75, 0.5), tolerance_m=0)
    assert remainder.contains(GridPoint(0.25, 0.5), tolerance_m=0)


def test_disjoint_intersection_returns_empty_area_result() -> None:
    left = Area.from_coordinates([(0, 0), (1, 0), (1, 1), (0, 1)], 4326)
    right = Area.from_coordinates([(2, 0), (3, 0), (3, 1), (2, 1)], 4326)

    assert left.intersection(right).geometry.is_empty


def test_difference_can_return_a_polygon_with_holes() -> None:
    outer = Area.from_coordinates([(0, 0), (4, 0), (4, 4), (0, 4)], 4326)
    inner = Area.from_coordinates([(1, 1), (3, 1), (3, 3), (1, 3)], 4326)

    result = outer.difference(inner)

    assert isinstance(result.geometry, Polygon)
    assert len(result.geometry.interiors) == 1
    assert result.geometry.is_valid


def test_intersection_can_return_disconnected_components() -> None:
    u_shape = Area.from_coordinates(
        [(0, 0), (3, 0), (3, 3), (2, 3), (2, 1), (1, 1), (1, 3), (0, 3)],
        4326,
    )
    crossbar = Area.from_coordinates([(0, 2), (3, 2), (3, 2.5), (0, 2.5)], 4326)

    result = u_shape.intersection(crossbar)

    assert isinstance(result.geometry, MultiPolygon)
    assert len(result.geometry.geoms) == 2


def test_area_equivalence_uses_symmetric_boundary_tolerance() -> None:
    left = Area.from_coordinates([(0, 0), (1, 0), (1, 1), (0, 1)], 4326)
    nearby = Area.from_coordinates([(0, 0), (1, 0), (1, 1.00005), (0, 1.00005)], 4326)

    assert left.is_equivalent(nearby, tolerance_m=10)
    assert not left.is_equivalent(nearby, tolerance_m=1)


def test_point_matching_preserves_order_and_duplicates() -> None:
    first = GridPoint(0, 0)
    second = GridPoint(1, 1)
    result = match_points([first, second, first], [first])

    assert result.points == (first, first)
    assert len(result.matches[0].targets) == 1

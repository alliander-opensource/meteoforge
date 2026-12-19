# SPDX-FileCopyrightText: 2025-2026 Contributors to the MeteoForge project
# SPDX-License-Identifier: MPL-2.0
"""CRS-aware geographical locations and geodesic area operations."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from math import asin, atan2, ceil, cos, degrees, isfinite, pi, radians, sin
from typing import TYPE_CHECKING

from pyproj import CRS, Geod, Transformer
from pyproj.exceptions import CRSError
from shapely import get_parts, make_valid
from shapely.geometry import MultiPolygon, Point, Polygon
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

if TYPE_CHECKING:
    from meteoforge.spatial_temporal.catalog import LocationResolution, NamedLocationCatalog

type CRSInput = CRS | int | str
type PolygonalGeometry = Polygon | MultiPolygon
DEFAULT_TOLERANCE_METERS = 40.0
_WGS84 = CRS.from_epsg(4326)
_GEOD = Geod(ellps="WGS84")
_MAX_GEODESIC_SEGMENT_METERS = 2_000.0
_COORDINATE_EPSILON_METERS = 1e-6


class SpatialError(ValueError):
    """Raised when a location or spatial operation is invalid."""


def normalize_crs(crs: CRSInput) -> CRS:
    """Return a supported two-dimensional CRS from any pyproj CRS input."""
    try:
        normalized = CRS.from_user_input(crs)
    except (CRSError, TypeError, ValueError) as error:
        raise SpatialError(f"Invalid coordinate reference system: {crs!r}") from error
    if normalized.is_deprecated:
        raise SpatialError(f"Deprecated CRS is not supported: {normalized.to_string()}")
    if not (normalized.is_geographic or normalized.is_projected):
        raise SpatialError("Only geographic and projected two-dimensional CRSs are supported.")
    return normalized


def _transformer(source: CRS, target: CRS) -> Transformer:
    return Transformer.from_crs(
        source,
        target,
        always_xy=True,
        allow_ballpark=False,
        only_best=True,
    )


def _transform_xy(x: float, y: float, source: CRS, target: CRS) -> tuple[float, float]:
    if source == target:
        return x, y
    transformer = _transformer(source, target)
    transformed_x, transformed_y = transformer.transform(x, y, errcheck=True)
    if not isfinite(transformed_x) or not isfinite(transformed_y):
        raise SpatialError(f"Coordinate transformation from {source.to_string()} failed.")
    return float(transformed_x), float(transformed_y)


def _validate_area_of_use(lon: float, lat: float, crs: CRS) -> None:
    area = crs.area_of_use
    if area is None:
        return
    lon = _normalize_longitude(lon)
    longitude_valid = (
        area.west <= lon <= area.east
        if area.west <= area.east
        else lon >= area.west or lon <= area.east
    )
    if not longitude_valid or not area.south <= lat <= area.north:
        raise SpatialError(
            f"Location ({lon}, {lat}) is outside the area of use for {crs.to_string()}."
        )


def _to_wgs84(x: float, y: float, crs: CRS) -> tuple[float, float]:
    lon, lat = _transform_xy(x, y, crs, _WGS84)
    if not -90.0 <= lat <= 90.0:
        raise SpatialError(f"Latitude {lat} is outside the valid WGS84 range.")
    _validate_area_of_use(lon, lat, crs)
    return lon, lat


def _validate_tolerance(tolerance_m: float) -> float:
    if isinstance(tolerance_m, bool) or not isinstance(tolerance_m, int | float):
        raise TypeError("tolerance_m must be a number.")
    tolerance = float(tolerance_m)
    if not isfinite(tolerance) or tolerance < 0:
        raise ValueError("tolerance_m must be finite and non-negative.")
    return tolerance


class TolerancePolicy:
    """Mutable project-wide default with explicit per-operation overrides."""

    def __init__(self, default_m: float = DEFAULT_TOLERANCE_METERS) -> None:
        """Create a policy using a default geodesic tolerance in meters."""
        self._default_m = _validate_tolerance(default_m)

    @property
    def default_m(self) -> float:
        """Return the default comparison tolerance in meters."""
        return self._default_m

    @default_m.setter
    def default_m(self, value: float) -> None:
        self._default_m = _validate_tolerance(value)

    def resolve(self, override_m: float | None = None) -> float:
        """Return a validated per-operation override or the configured default."""
        return self.default_m if override_m is None else _validate_tolerance(override_m)


DEFAULT_TOLERANCE_POLICY = TolerancePolicy()


def _validate_coordinate(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(f"{name} must be a number.")
    coordinate = float(value)
    if not isfinite(coordinate):
        raise ValueError(f"{name} must be finite.")
    return coordinate


def _normalize_longitude(lon: float) -> float:
    return (lon + 180.0) % 360.0 - 180.0


def _geodesic_line(coordinates: Iterable[Sequence[float]], crs: CRS) -> list[tuple[float, float]]:
    source: list[tuple[float, float]] = []
    for coordinate in coordinates:
        if len(coordinate) != 2:
            raise SpatialError("Only two-dimensional coordinates are supported.")
        source.append(
            (
                _validate_coordinate(coordinate[0], "x"),
                _validate_coordinate(coordinate[1], "y"),
            )
        )
    if len(source) < 2:
        raise SpatialError("A polygon ring must have at least two coordinates.")
    wgs84 = [_to_wgs84(x, y, crs) for x, y in source]
    densified: list[tuple[float, float]] = [wgs84[0]]
    for (lon1, lat1), (lon2, lat2) in zip(wgs84, wgs84[1:], strict=False):
        azimuth, _, distance = _GEOD.inv(lon1, lat1, lon2, lat2)
        segments = max(1, ceil(abs(distance) / _MAX_GEODESIC_SEGMENT_METERS))
        if segments > 1:
            densified.extend(_GEOD.npts(lon1, lat1, lon2, lat2, segments - 1))
        densified.append((lon2, lat2))
    return densified


def _geometry_rings(geometry: BaseGeometry) -> Iterable[list[Sequence[float]]]:
    if isinstance(geometry, Polygon):
        yield list(geometry.exterior.coords)
        for interior in geometry.interiors:
            yield list(interior.coords)
    elif isinstance(geometry, MultiPolygon):
        for polygon in geometry.geoms:
            yield from _geometry_rings(polygon)
    else:
        raise TypeError("Area geometry must be a Polygon or MultiPolygon.")


def _geometry_center(geometries: Iterable[tuple[BaseGeometry, CRS]]) -> tuple[float, float]:
    points = [
        point
        for geometry, crs in geometries
        for ring in _geometry_rings(geometry)
        for point in _geodesic_line(ring, crs)[:-1]
    ]
    if not points:
        raise SpatialError("Cannot determine a projection center for an empty area.")
    vectors = [
        (
            cos(radians(lat)) * cos(radians(lon)),
            cos(radians(lat)) * sin(radians(lon)),
            sin(radians(lat)),
        )
        for lon, lat in points
    ]
    x = sum(vector[0] for vector in vectors)
    y = sum(vector[1] for vector in vectors)
    z = sum(vector[2] for vector in vectors)
    length = (x * x + y * y + z * z) ** 0.5
    if length < 1e-12:
        return points[0]
    lon = degrees(atan2(y, x))
    lat = degrees(asin(z / length))
    return lon, lat


def _local_metric_crs(center: tuple[float, float]) -> CRS:
    lon, lat = center
    return CRS.from_proj4(
        f"+proj=aeqd +lat_0={lat:.12f} +lon_0={lon:.12f} +datum=WGS84 +units=m +no_defs +type=crs"
    )


def _projected_geometry(geometry: BaseGeometry, source: CRS, target: CRS) -> PolygonalGeometry:
    polygons = list(geometry.geoms) if isinstance(geometry, MultiPolygon) else [geometry]
    projected: list[Polygon] = []
    transformer = _transformer(_WGS84, target)
    for polygon in polygons:
        if not isinstance(polygon, Polygon):
            continue
        rings = [polygon.exterior, *polygon.interiors]
        projected_rings = []
        for ring in rings:
            points = _geodesic_line(ring.coords, source)
            projected_rings.append(
                [transformer.transform(lon, lat, errcheck=True) for lon, lat in points]
            )
        projected.append(Polygon(projected_rings[0], projected_rings[1:]))
    if not projected:
        return Polygon()
    result = unary_union(projected)
    if isinstance(result, Polygon | MultiPolygon):
        return result
    polygon_parts = [part for part in get_parts(result) if isinstance(part, Polygon)]
    merged = unary_union(polygon_parts) if polygon_parts else Polygon()
    return merged if isinstance(merged, Polygon | MultiPolygon) else Polygon()


def _polygonal_only(geometry: BaseGeometry) -> PolygonalGeometry:
    if isinstance(geometry, Polygon | MultiPolygon):
        return geometry
    polygons = []
    for part in get_parts(geometry):
        if isinstance(part, Polygon):
            polygons.append(part)
        elif isinstance(part, MultiPolygon):
            polygons.extend(part.geoms)
    merged = unary_union(polygons) if polygons else Polygon()
    return merged if isinstance(merged, Polygon | MultiPolygon) else Polygon()


def _transform_polygonal_geometry(
    geometry: PolygonalGeometry,
    source: CRS,
    target: CRS,
) -> PolygonalGeometry:
    """Transform polygon components and discard components collapsed by reprojection."""
    transformer = _transformer(source, target)
    polygons = geometry.geoms if isinstance(geometry, MultiPolygon) else (geometry,)
    transformed_polygons: list[Polygon] = []

    def transform_ring(coordinates: Iterable[Sequence[float]]) -> list[tuple[float, float]]:
        converted = []
        for coordinate in coordinates:
            if len(coordinate) != 2:
                raise SpatialError("Only two-dimensional coordinates are supported.")
            x, y = transformer.transform(coordinate[0], coordinate[1], errcheck=True)
            converted.append((float(x), float(y)))
        return converted

    for polygon in polygons:
        converted: BaseGeometry = Polygon(
            transform_ring(polygon.exterior.coords),
            [transform_ring(interior.coords) for interior in polygon.interiors],
        )
        if not converted.is_valid:
            converted = make_valid(converted)
        polygonal = _polygonal_only(converted)
        if isinstance(polygonal, Polygon):
            if not polygonal.is_empty and polygonal.area > 0:
                transformed_polygons.append(polygonal)
        else:
            transformed_polygons.extend(
                part for part in polygonal.geoms if not part.is_empty and part.area > 0
            )
    if not transformed_polygons:
        return Polygon()
    return _polygonal_only(unary_union(transformed_polygons))


def _geographic_bounds(
    points: Iterable[tuple[float, float]],
    crs: CRS,
) -> tuple[float, float, float, float, bool]:
    transformer = _transformer(_WGS84, crs)
    coordinates = [
        transformer.transform(lon, lat, errcheck=True)
        for lon, lat in points
    ]
    if not coordinates:
        raise SpatialError("Cannot calculate bounds for an empty geometry.")
    longitude_axis = next(
        (axis for axis in crs.axis_info if axis.direction.lower() in {"east", "west"}),
        None,
    )
    angular_unit = longitude_axis.unit_conversion_factor if longitude_axis is not None else radians(1.0)
    period = 2.0 * pi / angular_unit
    half_period = period / 2.0
    longitudes = sorted((x + half_period) % period - half_period for x, _ in coordinates)
    latitudes = [y for _, y in coordinates]
    if len(longitudes) == 1:
        west = east = longitudes[0]
        wraps = False
    else:
        gaps = [
            (longitudes[(index + 1) % len(longitudes)] - longitudes[index]) % 360.0
            for index in range(len(longitudes))
        ]
        gap_index = max(range(len(gaps)), key=gaps.__getitem__)
        west = longitudes[(gap_index + 1) % len(longitudes)]
        east = longitudes[gap_index]
        wraps = west > east
    return west, min(latitudes), east, max(latitudes), wraps


@dataclass(frozen=True, slots=True)
class BoundingBox:
    """A location extent in its original CRS; longitude extents may wrap at the antimeridian."""

    min_x: float
    min_y: float
    max_x: float
    max_y: float
    crs: CRS
    wraps_antimeridian: bool = False

    @property
    def as_tuple(self) -> tuple[float, float, float, float]:
        """Return the bounds as (min_x, min_y, max_x, max_y)."""
        return self.min_x, self.min_y, self.max_x, self.max_y


class Location(ABC):
    """Base class for immutable-in-practice 2D locations with a preserved source CRS."""

    def __init__(
        self,
        crs: CRSInput,
        *,
        name: str | None = None,
        description: str | None = None,
        tolerance_policy: TolerancePolicy | None = None,
    ) -> None:
        """Create a location with optional display metadata."""
        self.crs = normalize_crs(crs)
        if name is not None and (not isinstance(name, str) or not name.strip()):
            raise ValueError("name must be a non-empty string when provided.")
        if description is not None and not isinstance(description, str):
            raise TypeError("description must be a string when provided.")
        self.name = name
        self._description = description
        self.tolerance_policy = tolerance_policy or DEFAULT_TOLERANCE_POLICY

    @property
    @abstractmethod
    def bounding_box(self) -> BoundingBox:
        """Return a bounding box in this location's CRS."""

    @property
    def coordinate_order(self) -> tuple[str, str]:
        """Return the x/y coordinate labels used by this API."""
        if self.crs.is_geographic:
            return "longitude", "latitude"
        axes = self.crs.axis_info
        if len(axes) >= 2:
            east_west = next(
                (axis.name.lower() for axis in axes if axis.direction.lower() in {"east", "west"}),
                "easting",
            )
            north_south = next(
                (axis.name.lower() for axis in axes if axis.direction.lower() in {"north", "south"}),
                "northing",
            )
            return east_west, north_south
        return "x", "y"

    @property
    def description(self) -> str:
        """Return supplied or generated lay description."""
        if self._description is not None:
            return self._description
        return f"{type(self).__name__} in {self.crs.to_string()}"

    @property
    def summary(self) -> dict[str, object]:
        """Return human-readable base properties."""
        return {
            "type": type(self).__name__,
            "name": self.name,
            "description": self.description,
            "coordinate_order": self.coordinate_order,
            "crs": self.crs.to_string(),
            "bounding_box": self.bounding_box,
        }

    @abstractmethod
    def to_crs(self, target_crs: CRSInput) -> Location:
        """Return a transformed copy while leaving this location unchanged."""


class GridPoint(Location):
    """A two-dimensional x/y coordinate with geodesic comparison methods."""

    def __init__(
        self,
        x: float,
        y: float,
        crs: CRSInput = 4326,
        *,
        name: str | None = None,
        description: str | None = None,
        tolerance_policy: TolerancePolicy | None = None,
    ) -> None:
        """Create a point from x/y coordinates in the supplied CRS."""
        super().__init__(
            crs,
            name=name,
            description=description,
            tolerance_policy=tolerance_policy,
        )
        self.x = _validate_coordinate(x, "x")
        self.y = _validate_coordinate(y, "y")
        self.longitude, self.latitude = _to_wgs84(self.x, self.y, self.crs)

    @property
    def bounding_box(self) -> BoundingBox:
        """Return the exact point as a zero-area bounding box."""
        return BoundingBox(self.x, self.y, self.x, self.y, self.crs)

    def distance_to(self, other: GridPoint) -> float:
        """Return WGS84 ellipsoidal distance to another point in meters."""
        if not isinstance(other, GridPoint):
            raise TypeError("other must be a GridPoint.")
        _, _, distance = _GEOD.inv(self.longitude, self.latitude, other.longitude, other.latitude)
        return abs(float(distance))

    def matches(self, other: GridPoint, tolerance_m: float | None = None) -> bool:
        """Return whether another point is within the geodesic tolerance."""
        return self.distance_to(other) <= self.tolerance_policy.resolve(tolerance_m)

    def to_crs(self, target_crs: CRSInput) -> GridPoint:
        """Return a transformed point without changing the original."""
        target = normalize_crs(target_crs)
        x, y = _transform_xy(self.x, self.y, self.crs, target)
        return GridPoint(
            x,
            y,
            target,
            name=self.name,
            description=self._description,
            tolerance_policy=self.tolerance_policy,
        )

    def to_named(
        self,
        catalog: NamedLocationCatalog,
        *,
        tolerance_m: float | None = None,
        nearest: bool = False,
    ) -> LocationResolution:
        """Resolve this point to named catalog entries within a tolerance."""
        return catalog.resolve(self, tolerance_m=tolerance_m, nearest=nearest)

    def __repr__(self) -> str:
        """Return a concise coordinate representation."""
        return f"GridPoint(x={self.x!r}, y={self.y!r}, crs={self.crs.to_string()!r})"


class AreaGeometry(Location):
    """Common behavior for connected areas and derived area operation results."""

    geometry: PolygonalGeometry

    @property
    def bounding_box(self) -> BoundingBox:
        """Return the area bounds in its preserved source CRS."""
        if self.geometry.is_empty:
            return BoundingBox(0.0, 0.0, 0.0, 0.0, self.crs)
        if self.crs.is_geographic:
            points = [
                point
                for ring in _geometry_rings(self.geometry)
                for point in _geodesic_line(ring, self.crs)
            ]
            west, south, east, north, wraps = _geographic_bounds(points, self.crs)
            return BoundingBox(west, south, east, north, self.crs, wraps)
        transformer = _transformer(_WGS84, self.crs)
        coordinates = [
            transformer.transform(lon, lat, errcheck=True)
            for ring in _geometry_rings(self.geometry)
            for lon, lat in _geodesic_line(ring, self.crs)
        ]
        xs, ys = zip(*coordinates, strict=True)
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)
        return BoundingBox(min_x, min_y, max_x, max_y, self.crs)

    def _project(self, target: CRS) -> PolygonalGeometry:
        return _projected_geometry(self.geometry, self.crs, target)

    def contains(
        self,
        other: GridPoint | AreaGeometry,
        tolerance_m: float | None = None,
    ) -> bool:
        """Return whether a point or every point of an area lies within the area plus tolerance."""
        tolerance = self.tolerance_policy.resolve(tolerance_m)
        if self.geometry.is_empty:
            return False
        if isinstance(other, GridPoint):
            local = _local_metric_crs((other.longitude, other.latitude))
            projected = self._project(local)
            return Point(0.0, 0.0).distance(projected) <= tolerance
        if not isinstance(other, AreaGeometry):
            raise TypeError("other must be a GridPoint or AreaGeometry.")
        if other.geometry.is_empty:
            return True
        center = _geometry_center(((self.geometry, self.crs), (other.geometry, other.crs)))
        local = _local_metric_crs(center)
        target = self._project(local)
        candidate = other._project(local)
        return bool(target.buffer(tolerance).covers(candidate))

    def intersection(self, other: AreaGeometry) -> AreaResult:
        """Return the shared area in this area's CRS."""
        return self._operate(other, "intersection")

    def difference(self, other: AreaGeometry) -> AreaResult:
        """Return the portion of this area outside another area, in this area's CRS."""
        return self._operate(other, "difference")

    def _operate(self, other: AreaGeometry, operation: str) -> AreaResult:
        if not isinstance(other, AreaGeometry):
            raise TypeError("other must be an AreaGeometry.")
        if self.geometry.is_empty:
            return AreaResult(Polygon(), self.crs, tolerance_policy=self.tolerance_policy)
        if other.geometry.is_empty:
            output = self.geometry if operation == "difference" else Polygon()
            return AreaResult(output, self.crs, tolerance_policy=self.tolerance_policy)
        center = _geometry_center(((self.geometry, self.crs), (other.geometry, other.crs)))
        local = _local_metric_crs(center)
        left = self._project(local)
        right = other._project(local)
        result = left.intersection(right) if operation == "intersection" else left.difference(right)
        result = _polygonal_only(result)
        if result.is_empty:
            return AreaResult(Polygon(), self.crs, tolerance_policy=self.tolerance_policy)
        in_source = _transform_polygonal_geometry(result, local, self.crs)
        return AreaResult(
            _polygonal_only(in_source),
            self.crs,
            tolerance_policy=self.tolerance_policy,
        )

    def is_equivalent(
        self,
        other: AreaGeometry,
        tolerance_m: float | None = None,
    ) -> bool:
        """Compare boundaries using a symmetric geodesic-distance approximation."""
        if not isinstance(other, AreaGeometry):
            raise TypeError("other must be an AreaGeometry.")
        tolerance = self.tolerance_policy.resolve(tolerance_m)
        if self.geometry.is_empty or other.geometry.is_empty:
            return self.geometry.is_empty and other.geometry.is_empty
        center = _geometry_center(((self.geometry, self.crs), (other.geometry, other.crs)))
        local = _local_metric_crs(center)
        left = self._project(local).boundary
        right = other._project(local).boundary
        return left.hausdorff_distance(right) <= tolerance

    def to_crs(self, target_crs: CRSInput) -> AreaResult:
        """Return a geodesically densified copy transformed to another CRS."""
        target = normalize_crs(target_crs)
        if self.geometry.is_empty:
            return AreaResult(
                Polygon(),
                target,
                name=self.name,
                description=self._description,
                tolerance_policy=self.tolerance_policy,
            )
        # Densify geodesic boundaries before reprojection so the original paths are retained.
        center = _geometry_center(((self.geometry, self.crs),))
        local = _local_metric_crs(center)
        projected = self._project(local)
        converted = _transform_polygonal_geometry(projected, local, target)
        return AreaResult(
            _polygonal_only(converted),
            target,
            name=self.name,
            description=self._description,
            tolerance_policy=self.tolerance_policy,
        )


class Area(AreaGeometry):
    """A user-supplied single connected polygon without holes."""

    def __init__(
        self,
        geometry: Polygon,
        crs: CRSInput,
        *,
        name: str | None = None,
        description: str | None = None,
        tolerance_policy: TolerancePolicy | None = None,
    ) -> None:
        """Validate and retain one connected, hole-free Shapely polygon."""
        super().__init__(
            crs,
            name=name,
            description=description,
            tolerance_policy=tolerance_policy,
        )
        if not isinstance(geometry, Polygon):
            raise TypeError("Area requires a Shapely Polygon.")
        if geometry.is_empty or not geometry.is_valid:
            raise SpatialError("Area geometry must be non-empty and valid.")
        if geometry.interiors:
            raise SpatialError("Input areas cannot contain holes.")
        self.geometry = geometry
        for lon, lat in _geodesic_line(geometry.exterior.coords, self.crs):
            _validate_area_of_use(lon, lat, self.crs)

    @classmethod
    def from_coordinates(
        cls,
        coordinates: Iterable[tuple[float, float]],
        crs: CRSInput,
        *,
        name: str | None = None,
        description: str | None = None,
        tolerance_policy: TolerancePolicy | None = None,
    ) -> Area:
        """Construct an area from a sequence of exterior-ring x/y coordinates."""
        points = list(coordinates)
        if len(points) < 3:
            raise SpatialError("An area requires at least three boundary coordinates.")
        return cls(
            Polygon(points),
            crs,
            name=name,
            description=description,
            tolerance_policy=tolerance_policy,
        )


class AreaResult(AreaGeometry):
    """A boolean-operation result that may be empty, disconnected, or contain holes."""

    def __init__(
        self,
        geometry: PolygonalGeometry,
        crs: CRSInput,
        *,
        name: str | None = None,
        description: str | None = None,
        tolerance_policy: TolerancePolicy | None = None,
    ) -> None:
        """Retain a polygonal result, including empty and complex geometries."""
        super().__init__(
            crs,
            name=name,
            description=description,
            tolerance_policy=tolerance_policy,
        )
        if not isinstance(geometry, Polygon | MultiPolygon):
            raise TypeError("AreaResult requires a Polygon or MultiPolygon.")
        if not geometry.is_empty and not geometry.is_valid:
            raise SpatialError("Area result geometry must be valid.")
        if not geometry.is_empty:
            for ring in _geometry_rings(geometry):
                _geodesic_line(ring, self.crs)
        self.geometry = geometry


@dataclass(frozen=True, slots=True)
class PointMatch:
    """One matched source point and the target(s) that matched it."""

    source: GridPoint
    targets: tuple[GridPoint | AreaGeometry, ...]


@dataclass(frozen=True, slots=True)
class PointMatchResult:
    """Ordered, non-exclusive results from a gridpoint-list comparison."""

    matches: tuple[PointMatch, ...]

    @property
    def points(self) -> tuple[GridPoint, ...]:
        """Return matching source points, preserving order and duplicates."""
        return tuple(match.source for match in self.matches)


def match_points(
    source: Iterable[GridPoint],
    target: GridPoint | AreaGeometry | Iterable[GridPoint],
    tolerance_m: float | None = None,
    *,
    tolerance_policy: TolerancePolicy | None = None,
) -> PointMatchResult:
    """Match source points against one point, an area, or any of several target points."""
    tolerance = (tolerance_policy or DEFAULT_TOLERANCE_POLICY).resolve(tolerance_m)
    sources = tuple(source)
    if any(not isinstance(point, GridPoint) for point in sources):
        raise TypeError("source must contain only GridPoint objects.")
    if isinstance(target, AreaGeometry):
        matches = tuple(
            PointMatch(point, (target,))
            for point in sources
            if target.contains(point, tolerance)
        )
        return PointMatchResult(matches)
    targets = (target,) if isinstance(target, GridPoint) else tuple(target)
    if any(not isinstance(point, GridPoint) for point in targets):
        raise TypeError("target must be a GridPoint, AreaGeometry, or iterable of GridPoint objects.")
    matches = tuple(
        PointMatch(source_point, tuple(t for t in targets if source_point.matches(t, tolerance)))
        for source_point in sources
    )
    return PointMatchResult(tuple(match for match in matches if match.targets))

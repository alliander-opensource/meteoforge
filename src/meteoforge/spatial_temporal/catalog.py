# SPDX-FileCopyrightText: 2025-2026 Contributors to the MeteoForge project
# SPDX-License-Identifier: MPL-2.0
"""Storage-agnostic named gridpoint catalog and resolution results."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
from math import ceil
from uuid import UUID, uuid4

from pyproj import CRS, Geod

from meteoforge.spatial_temporal.geography import (
    DEFAULT_TOLERANCE_POLICY,
    GridPoint,
    SpatialError,
    TolerancePolicy,
    _normalize_longitude,
)

_GEOD = Geod(ellps="WGS84")
_MIN_NEAREST_DISTANCE_METERS = 20_000.0
_MAX_NEAREST_DISTANCE_METERS = 50_000.0
_NEAREST_DISTANCE_FRACTION = 0.10
_TIE_TOLERANCE_METERS = 1e-6


class ResolutionStatus(Enum):
    """Possible outcomes from resolving a coordinate against a catalog."""

    MATCH = "match"
    NO_MATCH = "no_match"
    AMBIGUOUS = "ambiguous"


@dataclass(frozen=True, slots=True)
class CatalogEntry:
    """One physical gridpoint with its catalog ID and display-name aliases."""

    id: UUID
    point: GridPoint
    names: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class LocationResolution:
    """Structured result for a catalog search."""

    status: ResolutionStatus
    entries: tuple[CatalogEntry, ...] = ()
    distances_m: tuple[float, ...] = ()
    max_distance_m: float | None = None

    @property
    def entry(self) -> CatalogEntry | None:
        """Return the sole match, or None for no-match and ambiguous results."""
        return self.entries[0] if self.status is ResolutionStatus.MATCH else None


def _normalized_name(name: str) -> str:
    if not isinstance(name, str):
        raise TypeError("Catalog names must be strings.")
    normalized = name.strip()
    if not normalized:
        raise ValueError("Catalog names cannot be empty.")
    return normalized.casefold()


def _same_coordinate(left: GridPoint, right: GridPoint) -> bool:
    return left.distance_to(right) <= _TIE_TOLERANCE_METERS


def _is_inside_area_of_use(lon: float, lat: float, crs: CRS) -> bool:
    area = crs.area_of_use
    if area is None:
        return True
    lon = _normalize_longitude(lon)
    longitude_valid = (
        area.west <= lon <= area.east
        if area.west <= area.east
        else lon >= area.west or lon <= area.east
    )
    return longitude_valid and area.south <= lat <= area.north


def _directional_area_limit(point: GridPoint, bearing: float, maximum_m: float) -> float:
    area = point.crs.area_of_use
    if area is None:
        return maximum_m

    def inside(distance: float) -> bool:
        lon, lat, _ = _GEOD.fwd(point.longitude, point.latitude, bearing, distance)
        return _is_inside_area_of_use(lon, lat, point.crs)

    if not inside(0.0):
        raise SpatialError("The search point is outside its CRS area of use.")
    step = 1_000.0
    previous = 0.0
    for distance in (min(index * step, maximum_m) for index in range(1, ceil(maximum_m / step) + 1)):
        if not inside(distance):
            low, high = previous, distance
            while high - low > 1.0:
                middle = (low + high) / 2.0
                if inside(middle):
                    low = middle
                else:
                    high = middle
            return low
        previous = distance
    return maximum_m


class NamedLocationCatalog:
    """In-memory named gridpoint catalog; persistence is intentionally external."""

    def __init__(self, tolerance_policy: TolerancePolicy | None = None) -> None:
        """Create an empty catalog without coupling it to a persistence backend."""
        self._entries: list[CatalogEntry] = []
        self.tolerance_policy = tolerance_policy or DEFAULT_TOLERANCE_POLICY

    @property
    def entries(self) -> tuple[CatalogEntry, ...]:
        """Return catalog entries in insertion order."""
        return tuple(self._entries)

    def add_gridpoint(self, point: GridPoint, names: tuple[str, ...] | list[str]) -> CatalogEntry:
        """Add a point or add aliases to an already cataloged physical coordinate."""
        if not isinstance(point, GridPoint):
            raise TypeError("point must be a GridPoint.")
        if isinstance(names, str):
            raise TypeError("names must be a sequence of strings, not a string.")
        display_names = tuple(name.strip() for name in names)
        normalized_names = tuple(_normalized_name(name) for name in display_names)
        if not display_names:
            raise ValueError("At least one catalog name is required.")
        if len(set(normalized_names)) != len(normalized_names):
            raise ValueError("Catalog names must be unique, ignoring case and outer whitespace.")

        existing_by_name = {
            _normalized_name(name): entry
            for entry in self._entries
            for name in entry.names
        }
        coordinate_entry = next(
            (entry for entry in self._entries if _same_coordinate(entry.point, point)),
            None,
        )
        for normalized, display in zip(normalized_names, display_names, strict=True):
            existing = existing_by_name.get(normalized)
            if existing is not None and not _same_coordinate(existing.point, point):
                raise ValueError(f"Name {display!r} is already assigned to a different coordinate.")

        if coordinate_entry is None:
            entry = CatalogEntry(uuid4(), point, display_names)
            self._entries.append(entry)
            return entry

        additions = tuple(
            display
            for normalized, display in zip(normalized_names, display_names, strict=True)
            if normalized not in existing_by_name
        )
        if additions:
            updated = replace(coordinate_entry, names=coordinate_entry.names + additions)
            self._entries[self._entries.index(coordinate_entry)] = updated
            return updated
        return coordinate_entry

    def find_by_name(self, name: str) -> CatalogEntry | None:
        """Look up one alias, ignoring case and surrounding whitespace."""
        normalized = _normalized_name(name)
        for entry in self._entries:
            if any(_normalized_name(alias) == normalized for alias in entry.names):
                return entry
        return None

    def resolve(
        self,
        point: GridPoint,
        *,
        tolerance_m: float | None = None,
        nearest: bool = False,
    ) -> LocationResolution:
        """Resolve a point within tolerance; optionally choose the nearest candidate."""
        if not isinstance(point, GridPoint):
            raise TypeError("point must be a GridPoint.")
        tolerance = self.tolerance_policy.resolve(tolerance_m)
        candidates = []
        for entry in self._entries:
            distance = point.distance_to(entry.point)
            if distance <= tolerance:
                candidates.append((distance, entry))
        candidates.sort(key=lambda item: item[0])
        if not candidates:
            return LocationResolution(ResolutionStatus.NO_MATCH)
        if nearest:
            closest = candidates[0][0]
            tied = tuple(
                (distance, entry)
                for distance, entry in candidates
                if abs(distance - closest) <= _TIE_TOLERANCE_METERS
            )
            if len(tied) > 1:
                return LocationResolution(
                    ResolutionStatus.AMBIGUOUS,
                    tuple(entry for _, entry in tied),
                    tuple(distance for distance, _ in tied),
                )
            return LocationResolution(ResolutionStatus.MATCH, (tied[0][1],), (tied[0][0],))
        if len(candidates) > 1:
            return LocationResolution(
                ResolutionStatus.AMBIGUOUS,
                tuple(entry for _, entry in candidates),
                tuple(distance for distance, _ in candidates),
            )
        distance, entry = candidates[0]
        return LocationResolution(ResolutionStatus.MATCH, (entry,), (distance,))

    def find_nearest(self, point: GridPoint) -> LocationResolution:
        """Find the nearest point within the CRS-aware maximum search distance.

        For a point, its bounding-box dimension is zero, so the distance formula
        resolves to the 20 km minimum. The CRS area of use can shorten that limit
        in the direction of each candidate.
        """
        if not isinstance(point, GridPoint):
            raise TypeError("point must be a GridPoint.")
        if not self._entries:
            return LocationResolution(
                ResolutionStatus.NO_MATCH,
                max_distance_m=_MIN_NEAREST_DISTANCE_METERS,
            )

        distances_and_bearings = []
        for entry in self._entries:
            bearing, _, distance = _GEOD.inv(
                point.longitude,
                point.latitude,
                entry.point.longitude,
                entry.point.latitude,
            )
            distances_and_bearings.append((abs(float(distance)), bearing, entry))
        bbox_dimension_m = 0.0
        maximum_distance = max(
            _MIN_NEAREST_DISTANCE_METERS,
            min(
                _MAX_NEAREST_DISTANCE_METERS,
                _NEAREST_DISTANCE_FRACTION * bbox_dimension_m,
            ),
        )
        candidates = []
        for distance, bearing, entry in distances_and_bearings:
            area_limit = _directional_area_limit(point, bearing, maximum_distance)
            allowed_distance = min(maximum_distance, area_limit)
            if distance <= allowed_distance and _is_inside_area_of_use(
                entry.point.longitude,
                entry.point.latitude,
                point.crs,
            ):
                candidates.append((distance, entry, allowed_distance))
        if not candidates:
            return LocationResolution(
                ResolutionStatus.NO_MATCH,
                max_distance_m=maximum_distance,
            )
        candidates.sort(key=lambda item: item[0])
        closest = candidates[0][0]
        tied = tuple(
            candidate
            for candidate in candidates
            if abs(candidate[0] - closest) <= _TIE_TOLERANCE_METERS
        )
        result_limit = min(candidate[2] for candidate in tied)
        if len(tied) > 1:
            return LocationResolution(
                ResolutionStatus.AMBIGUOUS,
                tuple(entry for _, entry, _ in tied),
                tuple(distance for distance, _, _ in tied),
                result_limit,
            )
        distance, entry, allowed_distance = tied[0]
        return LocationResolution(
            ResolutionStatus.MATCH,
            (entry,),
            (distance,),
            allowed_distance,
        )

"""NTO pair weights and precision-aware hole/electron distance metrics."""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Sequence

from ._common import D_ROUNDING_POLICY, MultiwfnSessionParseError


@dataclass(frozen=True)
class NtoPairRecord:
    pair_index: int
    weight: float
    cumulative_weight: float
    hole_orbital_identity: str | None = None
    electron_orbital_identity: str | None = None

    def __post_init__(self) -> None:
        if self.pair_index < 1:
            raise MultiwfnSessionParseError("NTO pair indices must be positive")
        if not 0.0 <= self.weight <= 1.0:
            raise MultiwfnSessionParseError("NTO pair weights must be within [0, 1]")
        if not 0.0 <= self.cumulative_weight <= 1.0 + 1.0e-9:
            raise MultiwfnSessionParseError("NTO cumulative weights must be within [0, 1]")

    def to_dict(self) -> dict[str, object]:
        return {
            "pair_index": self.pair_index,
            "weight": self.weight,
            "cumulative_weight": self.cumulative_weight,
            "hole_orbital_identity": self.hole_orbital_identity,
            "electron_orbital_identity": self.electron_orbital_identity,
        }


@dataclass(frozen=True)
class NtoPairSelection:
    cumulative_weight_cutoff: float
    retained_pair_count: int
    retained_pair_indices: tuple[int, ...]
    retained_cumulative_weight: float
    status: str

    def to_dict(self) -> dict[str, object]:
        return {
            "cumulative_weight_cutoff": self.cumulative_weight_cutoff,
            "retained_pair_count": self.retained_pair_count,
            "retained_pair_indices": list(self.retained_pair_indices),
            "retained_cumulative_weight": self.retained_cumulative_weight,
            "status": self.status,
        }


def select_nto_pairs_for_cumulative_cutoff(
    pairs: Sequence[NtoPairRecord], cutoff: float
) -> NtoPairSelection:
    selected_cutoff = float(cutoff)
    if not math.isfinite(selected_cutoff) or not 0.0 < selected_cutoff <= 1.0:
        raise MultiwfnSessionParseError("NTO cumulative-weight cutoff must be within (0, 1]")
    if not pairs:
        raise MultiwfnSessionParseError("NTO cutoff selection requires pair records")
    for pair in pairs:
        if pair.cumulative_weight >= selected_cutoff:
            retained = tuple(item.pair_index for item in pairs[: pair.pair_index])
            return NtoPairSelection(
                selected_cutoff, len(retained), retained, pair.cumulative_weight, "reached"
            )
    return NtoPairSelection(
        selected_cutoff,
        len(pairs),
        tuple(item.pair_index for item in pairs),
        pairs[-1].cumulative_weight,
        "printed_weights_below_cutoff",
    )


@dataclass(frozen=True)
class DPrecisionValidation:
    reported_D_angstrom: float
    derived_D_from_reported_centroids_angstrom: float
    centroid_decimal_places: int
    reported_D_decimal_places: int
    centroid_norm_uncertainty_angstrom: float
    reported_rounding_half_width_angstrom: float
    derived_interval_angstrom: tuple[float, float]
    reported_interval_angstrom: tuple[float, float]
    consistent: bool
    policy: str = D_ROUNDING_POLICY

    def to_dict(self) -> dict[str, object]:
        return {
            "reported_D_angstrom": self.reported_D_angstrom,
            "derived_D_from_reported_centroids_angstrom": (
                self.derived_D_from_reported_centroids_angstrom
            ),
            "centroid_decimal_places": self.centroid_decimal_places,
            "reported_D_decimal_places": self.reported_D_decimal_places,
            "centroid_norm_uncertainty_angstrom": self.centroid_norm_uncertainty_angstrom,
            "reported_rounding_half_width_angstrom": self.reported_rounding_half_width_angstrom,
            "derived_interval_angstrom": list(self.derived_interval_angstrom),
            "reported_interval_angstrom": list(self.reported_interval_angstrom),
            "consistent": self.consistent,
            "policy": self.policy,
        }


def validate_reported_D_precision(
    hole_centroid: Sequence[float],
    electron_centroid: Sequence[float],
    *,
    reported_D_angstrom: float,
    centroid_decimal_places: int,
    reported_D_decimal_places: int,
) -> DPrecisionValidation:
    """Validate rounded D by overlap of mathematically bounded true-value intervals."""

    if len(hole_centroid) != 3 or len(electron_centroid) != 3:
        raise MultiwfnSessionParseError("hole/electron centroids must have three values")
    derived = math.sqrt(
        sum(
            (float(electron_centroid[index]) - float(hole_centroid[index])) ** 2
            for index in range(3)
        )
    )
    coordinate_uncertainty = math.sqrt(3.0) * 10.0 ** (-centroid_decimal_places)
    reported_half_width = 0.5 * 10.0 ** (-reported_D_decimal_places)
    derived_interval = (
        max(0.0, derived - coordinate_uncertainty),
        derived + coordinate_uncertainty,
    )
    reported_interval = (
        max(0.0, reported_D_angstrom - reported_half_width),
        reported_D_angstrom + reported_half_width,
    )
    consistent = max(derived_interval[0], reported_interval[0]) <= min(
        derived_interval[1], reported_interval[1]
    ) + 1.0e-12
    return DPrecisionValidation(
        reported_D_angstrom,
        derived,
        centroid_decimal_places,
        reported_D_decimal_places,
        coordinate_uncertainty,
        reported_half_width,
        derived_interval,
        reported_interval,
        consistent,
    )

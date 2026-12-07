"""Labelled atom fragments and the two-fragment partition rule."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence


class FragmentContractError(ValueError):
    """Raised when a fragment definition or partition is invalid."""

    code = "FAILED_FRAGMENT_CONTRACT"


@dataclass(frozen=True)
class FragmentDefinition:
    """One generic zero-based atom partition used by an analysis."""

    fragment_id: str
    atom_indices: tuple[int, ...]

    def __post_init__(self) -> None:
        fragment_id = str(self.fragment_id).strip()
        indices = tuple(int(item) for item in self.atom_indices)
        if not fragment_id:
            raise FragmentContractError("fragment identifier is required")
        if not indices or min(indices) < 0 or len(set(indices)) != len(indices):
            raise FragmentContractError(
                "fragment definitions require unique zero-based atom indices"
            )
        object.__setattr__(self, "fragment_id", fragment_id)
        object.__setattr__(self, "atom_indices", indices)

    def to_dict(self) -> dict[str, object]:
        return {
            "fragment_id": self.fragment_id,
            "atom_indices": list(self.atom_indices),
        }


class BinaryPartitionError(FragmentContractError):
    """A two-fragment partition breaks the rule named by ``reason``.

    Reasons in check order: ``count``, ``labels``, ``atom_count``, ``empty``,
    ``duplicate``, ``overlap`` and ``coverage``. ``overlap``, ``missing`` and
    ``invalid`` hold sorted atom indices in the caller's index base, so each
    caller can raise its own error type and message.
    """

    def __init__(
        self,
        reason: str,
        message: str,
        *,
        overlap: Sequence[int] = (),
        missing: Sequence[int] = (),
        invalid: Sequence[int] = (),
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.overlap = tuple(overlap)
        self.missing = tuple(missing)
        self.invalid = tuple(invalid)


def validate_binary_partition(
    fragments: Iterable[Iterable[int]],
    atom_count: int | None,
    *,
    index_base: int = 0,
    labels: Sequence[str] | None = None,
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Return two fragments that hold every atom exactly once.

    Indices are converted with ``int`` and kept in the given order; valid
    indices run from ``index_base`` through ``index_base + atom_count - 1``.
    ``labels``, when given, must be unique.
    """

    selected = tuple(fragments)
    if len(selected) != 2:
        raise BinaryPartitionError(
            "count", "a binary partition requires exactly two fragments"
        )
    first, second = (tuple(int(index) for index in item) for item in selected)
    if labels is not None and len(set(labels)) != len(selected):
        raise BinaryPartitionError("labels", "fragment labels must be unique")
    if atom_count is None:
        raise BinaryPartitionError("atom_count", "atom count is required")
    if not first or not second:
        raise BinaryPartitionError("empty", "fragments must not be empty")
    if len(set(first)) != len(first) or len(set(second)) != len(second):
        raise BinaryPartitionError("duplicate", "a fragment repeats an atom index")
    overlap = sorted(set(first) & set(second))
    if overlap:
        raise BinaryPartitionError(
            "overlap", f"fragments overlap at atom indices {overlap}", overlap=overlap
        )
    expected = set(range(index_base, index_base + atom_count))
    supplied = set(first) | set(second)
    if supplied != expected:
        missing = sorted(expected - supplied)
        invalid = sorted(supplied - expected)
        raise BinaryPartitionError(
            "coverage",
            f"fragments must cover every atom exactly once: "
            f"missing={missing} invalid={invalid}",
            missing=missing,
            invalid=invalid,
        )
    return first, second


__all__ = [
    "BinaryPartitionError",
    "FragmentContractError",
    "FragmentDefinition",
    "validate_binary_partition",
]

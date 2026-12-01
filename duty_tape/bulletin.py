"""Volunteer bulletin beside the duty lookup: consent census + controlled rounding.

The in-house duty lookup (``duty``/``lockers``) is never rewritten here.  This
module builds a *separate* private bulletin from the actually received duty
volume, the locker dependency and the issue's signed personal cross-reference.

    1. ``build_census``  -> consented per-cell head counts (each person once).
    2. ``worksheet_rows`` -> internal worksheet: the two adjacent multiples of
       the agreed base for every cell and the absolute error either choice adds.
    3. ``round_matrix``  -> controlled rounding that still hits every held row
       and column marginal.  Among all admissible tables it first minimises the
       total absolute error, then takes the lexicographically smaller numeric
       sequence in the established row/column order.
    4. ``BulletinDesk``  -> binds census+rounding to an edition contract (signed
       agreement), signs the edition number, appends immutable records to a
       publication page, and answers authorised appeals.

Privacy posture: the published edition carries aggregates only (rounded
multiples and marginals).  Exact head counts, per-cell errors and per-person
assignments live in the internal worksheet / appeal index and are never part of
the public page.
"""

from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass, field
from itertools import product
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .canonical import canonical_bytes, sha256_bytes
from .receiver import utc_now
from .sealer import TestSealer

MAX_ENUMERATION = 2_000_000


# --------------------------------------------------------------------------
# errors


class BulletinError(RuntimeError):
    """Base class for bulletin problems."""


class CensusError(BulletinError):
    """The received duty volume cannot be turned into cells without guessing."""


class AgreementError(BulletinError):
    """The edition contract is malformed."""


class InternalOnly(BulletinError):
    """An operation is restricted to authorised internal seats."""


class RoundingConflict(BulletinError):
    """A fully specified contract cannot be satisfied.

    ``detail`` is a JSON-serialisable, independently reproducible description of
    the conflict (true cells, candidates, margins, budget and least-error
    marginal-consistent witnesses).
    """

    def __init__(self, message: str, detail: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.detail: Dict[str, Any] = detail or {}


# --------------------------------------------------------------------------
# small parsing helpers


def _csv_rows(text: str) -> List[Dict[str, str]]:
    return [dict(row) for row in csv.DictReader(io.StringIO(text))]


def _field(row: Dict[str, str], *names: str) -> str:
    for name in names:
        value = row.get(name)
        if value is not None and str(value).strip() != "":
            return str(value).strip()
    return ""


def _truthy(value: Any) -> bool:
    return str(value).strip().casefold() in {
        "1", "true", "yes", "y", "t", "on", "同意", "是", "公开",
    }


def _neighbours(count: int, base: int) -> Tuple[int, int]:
    """Return the downward and upward adjacent multiples of ``base``."""
    if base <= 0:
        raise AgreementError("base must be a positive integer")
    low = (count // base) * base
    if count % base == 0:
        return count, count
    return low, low + base


def _multiple_at_least(value: int, base: int) -> int:
    if value % base == 0:
        return value
    return ((value // base) + 1) * base


def _row_major(values: Sequence[int], width: int) -> List[List[int]]:
    return [list(values[i : i + width]) for i in range(0, len(values), width)]


def _flat(matrix: Sequence[Sequence[int]]) -> List[int]:
    return [value for row in matrix for value in row]


# --------------------------------------------------------------------------
# census


@dataclass
class Census:
    batch: str
    counts: Dict[Tuple[str, str], int]
    row_labels: List[str]
    column_labels: List[str]
    identities: Dict[str, Dict[str, str]]
    cell_of: Dict[str, Tuple[str, str]]
    excluded: List[Dict[str, str]]
    held: bool = False
    reasons: List[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    def _canonical(self) -> Dict[str, Any]:
        return {
            "batch": self.batch,
            "held": self.held,
            "reasons": sorted(self.reasons),
            "rows": sorted(self.row_labels),
            "columns": sorted(self.column_labels),
            "counts": [
                [row, column, self.counts[(row, column)]]
                for (row, column) in sorted(self.counts)
            ],
            "excluded": sorted(
                (item.get("person_id", ""), item.get("reason", ""))
                for item in self.excluded
            ),
        }

    def digest(self) -> str:
        return sha256_bytes(canonical_bytes(self._canonical()))

    def to_dict(self, *, include_identities: bool = False) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "schema": "duty-tape.bulletin-census/v1",
            "batch": self.batch,
            "held": self.held,
            "reasons": list(self.reasons),
            "rows": list(self.row_labels),
            "columns": list(self.column_labels),
            "counts": [
                {"row": row, "column": column, "count": self.counts[(row, column)]}
                for (row, column) in sorted(self.counts)
            ],
            "excluded": [dict(item) for item in self.excluded],
            "total": self.total,
            "digest": self.digest(),
        }
        if include_identities:
            out["identities"] = [
                {
                    "person_id": pid,
                    "name": info.get("name", ""),
                    "abbr": info.get("abbr", ""),
                    "primary_shift": self.cell_of.get(pid, ("", ""))[0],
                    "primary_zone": self.cell_of.get(pid, ("", ""))[1],
                }
                for pid, info in sorted(self.identities.items())
            ]
        return out

    @classmethod
    def from_dict(cls, obj: Dict[str, Any]) -> "Census":
        counts = {
            (item["row"], item["column"]): int(item["count"])
            for item in obj.get("counts", [])
        }
        rows = list(obj.get("rows") or [])
        columns = list(obj.get("columns") or [])
        for (row, column) in counts:
            if row not in rows:
                rows.append(row)
            if column not in columns:
                columns.append(column)
        identities: Dict[str, Dict[str, str]] = {}
        cell_of: Dict[str, Tuple[str, str]] = {}
        for item in obj.get("identities", []):
            pid = item["person_id"]
            identities[pid] = {
                "name": item.get("name", ""),
                "abbr": item.get("abbr", ""),
            }
            cell_of[pid] = (item.get("primary_shift", ""), item.get("primary_zone", ""))
        return cls(
            batch=obj.get("batch", ""),
            counts=counts,
            row_labels=rows,
            column_labels=columns,
            identities=identities,
            cell_of=cell_of,
            excluded=list(obj.get("excluded", [])),
            held=bool(obj.get("held", False)),
            reasons=list(obj.get("reasons", [])),
        )


def build_census(
    *,
    duty_csv: str,
    lockers_csv: str,
    contacts_csv: str,
    consent_csv: Optional[str],
    batch: str = "current",
) -> Census:
    """Group consented volunteers by self-confirmed primary shift / locker zone.

    Rules enforced (never guessed):

    * identity is resolved against the issue's signed personal cross-reference,
      first by ``person_id`` and only then by a unique ``name``; an ambiguous
      same-name/different-id row is an error, not a guess;
    * a person on more than one distinct shift must flag exactly one row as
      their primary shift (``is_primary``/``primary``/``self_confirmed``);
    * the primary locker zone must be unique among the primary-shift rows;
    * a whole-issue consent roster is required and must cover every received
      participant; anyone explicitly declining publication is silently
      excluded, while an uncovered participant holds the whole edition.

    A held census (missing roster or unresolved identities) yields no edition.
    """
    reasons: List[str] = []
    omitted: List[Dict[str, str]] = []

    if consent_csv is None or not consent_csv.strip():
        return Census(
            batch=batch,
            counts={},
            row_labels=[],
            column_labels=[],
            identities={},
            cell_of={},
            excluded=omitted,
            held=True,
            reasons=["missing whole-issue consent roster"],
        )

    # Consent roster --------------------------------------------------------
    roster_ids: Dict[str, bool] = {}
    roster_names: Dict[str, bool] = {}
    for row in _csv_rows(consent_csv):
        pid = _field(row, "person_id", "id")
        name = _field(row, "name")
        consented = _truthy(
            _field(row, "consent", "consented", "publish", "allow_for_bulletin", "public")
        )
        if pid:
            roster_ids[pid.casefold()] = consented
        elif name:
            roster_names[name.casefold()] = consented

    # Signed personal cross-reference --------------------------------------
    by_id: Dict[str, Dict[str, str]] = {}
    by_name: Dict[str, List[Dict[str, str]]] = {}
    for row in _csv_rows(contacts_csv):
        pid = _field(row, "person_id", "id")
        name = _field(row, "name")
        abbr = _field(row, "abbr", "abbreviation")
        entry = {"person_id": pid, "name": name, "abbr": abbr}
        if pid:
            by_id[pid.casefold()] = entry
        if name:
            by_name.setdefault(name.casefold(), []).append(entry)

    def resolve(person_id: str, name: str) -> Optional[Dict[str, str]]:
        if person_id and person_id.casefold() in by_id:
            return by_id[person_id.casefold()]
        candidates = by_name.get(name.casefold(), []) if name else []
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            reasons.append(
                f"ambiguous same-name signature for {name!r}; use the signed person_id"
            )
            return None
        reasons.append(
            f"duty row {person_id or name!r} is not in the signed personal cross-reference"
        )
        return None

    # Locker dependency ----------------------------------------------------
    locker_map: Dict[str, str] = {}
    for row in _csv_rows(lockers_csv):
        lid = _field(row, "locker_id", "id")
        zone = _field(row, "locker_number", "number", "zone")
        if lid:
            locker_map[lid] = zone

    # Gather received rows per resolved person -----------------------------
    people: Dict[str, Dict[str, Any]] = {}
    for row in _csv_rows(duty_csv):
        pid = _field(row, "person_id", "id")
        name = _field(row, "name")
        resolved = resolve(pid, name)
        if resolved is None:
            continue
        key = resolved["person_id"]
        shift = _field(row, "shift", "segment", "period")
        lid = _field(row, "locker_id", "locker")
        zone = locker_map.get(lid, "")
        if not shift:
            reasons.append(f"duty row for {key} has no shift segment")
            continue
        if not zone:
            reasons.append(f"duty row for {key} has locker {lid!r} with no primary zone")
            continue
        records = people.setdefault(key, {"info": resolved, "rows": []})
        records["rows"].append(
            {
                "shift": shift,
                "zone": zone,
                "confirmed_primary": _truthy(
                    _field(row, "is_primary", "primary", "self_confirmed", "confirmed")
                ),
                "confirmed_zone": _field(row, "primary_zone", "zone"),
            }
        )

    counts: Dict[Tuple[str, str], int] = {}
    identities: Dict[str, Dict[str, str]] = {}
    cell_of: Dict[str, Tuple[str, str]] = {}

    for pid, record in sorted(people.items()):
        info = record["info"]
        name = info.get("name", "")

        # Whole-issue roster coverage: absent rows cannot be inferred.
        if pid.casefold() in roster_ids:
            consent: Optional[bool] = roster_ids[pid.casefold()]
        elif name.casefold() in roster_names:
            consent = roster_names[name.casefold()]
        else:
            reasons.append(
                f"consent roster does not cover {name or pid}; whole-issue roster required"
            )
            continue
        if not consent:
            omitted.append({"person_id": pid, "name": name, "reason": "declined publication"})
            continue

        shifts = sorted({r["shift"] for r in record["rows"]})
        if len(shifts) == 1:
            primary_shift = shifts[0]
        else:
            flagged = sorted({r["shift"] for r in record["rows"] if r["confirmed_primary"]})
            if len(flagged) == 1:
                primary_shift = flagged[0]
            else:
                reasons.append(
                    f"{name or pid} is on several shift segments but has "
                    f"{len(flagged)} self-confirmed primary shift(s)"
                )
                continue

        zone_rows = [r for r in record["rows"] if r["shift"] == primary_shift]
        zones = sorted({r["zone"] for r in zone_rows})
        if len(zones) == 1:
            primary_zone = zones[0]
        else:
            preferred = sorted(
                {r["confirmed_zone"] for r in zone_rows if r["confirmed_zone"]}
            )
            if len(preferred) == 1 and preferred[0] in zones:
                primary_zone = preferred[0]
            else:
                reasons.append(
                    f"{name or pid} has several locker zones on the primary shift and "
                    f"no self-confirmed primary zone"
                )
                continue

        cell = (primary_shift, primary_zone)
        counts[cell] = counts.get(cell, 0) + 1
        identities[pid] = {"name": name, "abbr": info.get("abbr", "")}
        cell_of[pid] = cell

    row_labels = sorted({row for (row, _) in counts})
    column_labels = sorted({column for (_, column) in counts})
    return Census(
        batch=batch,
        counts=counts,
        row_labels=row_labels,
        column_labels=column_labels,
        identities=identities,
        cell_of=cell_of,
        excluded=omitted,
        held=bool(reasons),
        reasons=reasons,
    )


def census_from_terminal(
    root: str | Path,
    consent_csv: Optional[str],
    *,
    batch: Optional[str] = None,
    sealer: Optional[TestSealer] = None,
) -> Census:
    """Build a census from the *actually mounted* duty volume and locker dependency.

    The mounted duty/locker pair is only readable after its exact digest
    dependency is satisfied, so a blocked or old-generation duty volume never
    silently feeds the bulletin.  Delegating to ``QueryEndpoint`` also re-checks
    the mounted files against their receipted bodies.
    """
    from .query import QueryEndpoint
    from .receiver import RecoveryTerminal

    endpoint = QueryEndpoint(root, terminal=RecoveryTerminal(root, sealer=sealer))
    duty, lockers = endpoint._checked_duty_pair()
    contacts = endpoint._table("contacts", required=False)
    batch_id = batch or duty["entry"].get("batch", "current")
    return build_census(
        duty_csv=duty["text"],
        lockers_csv=lockers["text"],
        contacts_csv=contacts["text"] if contacts else "",
        consent_csv=consent_csv,
        batch=batch_id,
    )


# --------------------------------------------------------------------------
# edition contract (agreement)


@dataclass
class RoundPlan:
    base: int
    row_labels: List[str]
    column_labels: List[str]
    row_targets: List[Optional[int]]
    column_targets: List[Optional[int]]
    max_error: Optional[int]
    fixed_cells: Dict[Tuple[int, int], int]
    signatures: List[str]
    agreement_id: str = ""
    # ``min_cells`` are lower bounds in rounded units ("at least N"); unlike an
    # exact fixed cell they only remove candidates below the bound.  A cell in
    # ``free_cells`` is the agreement's explicitly non-fixed clause: it keeps its
    # adjacent multiples but ignores any lower-bound constraint that would
    # otherwise apply to it.
    min_cells: Dict[Tuple[int, int], int] = field(default_factory=dict)
    free_cells: List[Tuple[int, int]] = field(default_factory=list)

    def is_signed(self) -> bool:
        return bool(self.signatures) and all(str(s).strip() for s in self.signatures)

    def _canonical(self) -> Dict[str, Any]:
        return {
            "base": self.base,
            "rows": self.row_labels,
            "columns": self.column_labels,
            "row_targets": self.row_targets,
            "column_targets": self.column_targets,
            "max_error": self.max_error,
            "fixed_cells": sorted([list(k) + [v] for k, v in self.fixed_cells.items()]),
            "min_cells": sorted([list(k) + [v] for k, v in self.min_cells.items()]),
            "free_cells": sorted([list(cell) for cell in self.free_cells]),
            "signatures": self.signatures,
        }

    def digest(self) -> str:
        return sha256_bytes(canonical_bytes(self._canonical()))

    @classmethod
    def from_dict(cls, obj: Dict[str, Any]) -> "RoundPlan":
        if not isinstance(obj, dict):
            raise AgreementError("edition agreement must be a JSON object")
        base = int(obj.get("base", 0))
        if base < 1:
            raise AgreementError("edition agreement needs a positive integer base")
        rows = list(obj.get("rows") or obj.get("row_labels") or [])
        columns = list(obj.get("columns") or obj.get("column_labels") or [])
        row_targets = _normalise_targets(
            obj.get("row_targets", obj.get("row_edges", obj.get("row_margins"))),
            "row",
            base,
        )
        column_targets = _normalise_targets(
            obj.get("column_targets", obj.get("column_edges", obj.get("column_margins"))),
            "column",
            base,
        )
        max_error_raw = obj.get(
            "max_error", obj.get("total_error_budget", obj.get("error_budget"))
        )
        max_error = None if max_error_raw is None else int(max_error_raw)
        if max_error is not None and max_error < 0:
            raise AgreementError("max_error must be non-negative")
        signatures = [str(s) for s in obj.get("signatures", [])]
        if not signatures and _truthy(obj.get("signed", "")):
            signatures = [str(obj.get("signed_by", "signed"))]

        fixed_cells: Dict[Tuple[int, int], int] = {}
        min_cells: Dict[Tuple[int, int], int] = {}
        for item in obj.get("fixed_cells", obj.get("fixed", [])) or []:
            row = _label_index(item.get("row"), rows, "row")
            column = _label_index(item.get("column", item.get("col")), columns, "column")
            if "value" in item:
                value = int(item["value"])
                if value % base != 0:
                    raise AgreementError(
                        f"fixed cell value {value} is not a multiple of base {base}"
                    )
                fixed_cells[(row, column)] = value
            elif "min" in item:
                min_cells[(row, column)] = int(item["min"])
            elif "at_least" in item:
                min_cells[(row, column)] = int(item["at_least"])
            else:
                raise AgreementError(f"fixed cell {item!r} needs a value/min")
        for item in obj.get("min_cells", []) or []:
            row = _label_index(item.get("row"), rows, "row")
            column = _label_index(item.get("column", item.get("col")), columns, "column")
            min_cells[(row, column)] = int(item["min"])

        free_cells: List[Tuple[int, int]] = []
        for item in obj.get("free_cells", obj.get("non_fixed_cells", [])) or []:
            row = _label_index(item.get("row"), rows, "row")
            column = _label_index(item.get("column", item.get("col")), columns, "column")
            free_cells.append((row, column))

        plan = cls(
            base=base,
            row_labels=rows,
            column_labels=columns,
            row_targets=row_targets,
            column_targets=column_targets,
            max_error=max_error,
            fixed_cells=fixed_cells,
            signatures=signatures,
            agreement_id=str(obj.get("agreement_id", "")),
            min_cells=min_cells,
            free_cells=free_cells,
        )
        if not plan.agreement_id:
            plan.agreement_id = plan.digest()
        return plan


def _normalise_targets(values: Any, axis: str, base: int) -> List[Optional[int]]:
    if values is None:
        return []
    if not isinstance(values, (list, tuple)):
        raise AgreementError(f"{axis}_targets must be a list")
    out: List[Optional[int]] = []
    for value in values:
        if value is None:
            out.append(None)
            continue
        number = int(value)
        if number % base != 0:
            raise AgreementError(
                f"{axis} edge {number} is not a multiple of the agreed base {base}"
            )
        out.append(number)
    return out


def _label_index(label: Any, labels: Sequence[str], axis: str) -> int:
    if isinstance(label, int) and not isinstance(label, bool):
        index = label
    else:
        if label not in labels:
            raise AgreementError(f"fixed {axis} label {label!r} is not in the agreed order")
        index = list(labels).index(label)
    if index < 0:
        raise AgreementError(f"negative {axis} index")
    return index


# --------------------------------------------------------------------------
# internal worksheet


def worksheet_rows(census: Census, plan: RoundPlan, *, internal: bool = False) -> List[Dict[str, Any]]:
    """Per-cell adjacent multiples and the absolute error each choice introduces.

    This worksheet carries exact head counts, so it is restricted to authorised
    internal seats and never part of the public page.
    """
    if not internal:
        raise InternalOnly("worksheet distribution is restricted to authorised internal seats")
    labels_r = list(plan.row_labels or census.row_labels)
    labels_c = list(plan.column_labels or census.column_labels)
    rows: List[Dict[str, Any]] = []
    for i, row_label in enumerate(labels_r):
        for j, column_label in enumerate(labels_c):
            count = census.counts.get((row_label, column_label), 0)
            low, high = _neighbours(count, plan.base)
            fixed = plan.fixed_cells.get((i, j))
            minimum = plan.min_cells.get((i, j))
            free = (i, j) in plan.free_cells
            if fixed is not None:
                candidates = [fixed]
            else:
                candidates = sorted({low, high})
                if minimum is not None and not free:
                    candidates = [
                        value
                        for value in candidates
                        if value >= _multiple_at_least(minimum, plan.base)
                    ]
            rows.append(
                {
                    "row": row_label,
                    "column": column_label,
                    "count": count,
                    "base": plan.base,
                    "down": {"multiple": low, "abs_error": count - low},
                    "up": {"multiple": high, "abs_error": high - count},
                    "fixed": fixed,
                    "min": minimum,
                    "free": free,
                    "candidates": candidates,
                }
            )
    return rows


# --------------------------------------------------------------------------
# controlled rounding


def round_matrix(census: Census, plan: RoundPlan) -> Dict[str, Any]:
    """Controlled rounding: hit every held marginal, then min error, then lexicographic."""
    labels_r = list(plan.row_labels or census.row_labels)
    labels_c = list(plan.column_labels or census.column_labels)
    if not labels_r or not labels_c:
        raise RoundingConflict(
            "no cells to round",
            {"rows": labels_r, "columns": labels_c, "reason": "empty table"},
        )

    if len(plan.row_targets) and len(plan.row_targets) != len(labels_r):
        raise AgreementError("row_targets length does not match the agreed row order")
    if len(plan.column_targets) and len(plan.column_targets) != len(labels_c):
        raise AgreementError("column_targets length does not match the agreed column order")

    true_matrix: List[List[int]] = []
    full_sets: List[List[int]] = []
    effective_sets: List[List[int]] = []
    for i in range(len(labels_r)):
        true_row: List[int] = []
        for j in range(len(labels_c)):
            count = census.counts.get((labels_r[i], labels_c[j]), 0)
            low, high = _neighbours(count, plan.base)
            fixed = plan.fixed_cells.get((i, j))
            minimum = plan.min_cells.get((i, j))
            free = (i, j) in plan.free_cells
            true_row.append(count)
            if fixed is not None:
                values = [fixed]
            else:
                values = [low] if low == high else [low, high]
                if minimum is not None and not free:
                    values = [
                        value
                        for value in values
                        if value >= _multiple_at_least(minimum, plan.base)
                    ]
                if not values:
                    detail = {
                        "schema": "duty-tape.bulletin-conflict/v1",
                        "reason": "cell lower bound excludes both adjacent multiples",
                        "row": labels_r[i],
                        "column": labels_c[j],
                        "true_count": count,
                        "min": minimum,
                        "base": plan.base,
                        "agreement_digest": plan.digest(),
                    }
                    detail["conflict_digest"] = sha256_bytes(canonical_bytes(detail))
                    raise RoundingConflict(
                        "cell lower bound excludes both adjacent multiples", detail
                    )
            full_sets.append([low] if low == high else [low, high])
            effective_sets.append(values)
        true_matrix.append(true_row)
    true_flat = _flat(true_matrix)

    row_targets = plan.row_targets or [None] * len(labels_r)
    column_targets = plan.column_targets or [None] * len(labels_c)

    # A fully specified row/column pair whose totals disagree can never work.
    if all(t is not None for t in row_targets) and all(t is not None for t in column_targets):
        if sum(row_targets) != sum(column_targets):  # type: ignore[arg-type]
            detail = _conflict_detail(
                true_matrix,
                full_sets,
                labels_r,
                labels_c,
                row_targets,
                column_targets,
                plan,
                reason="row and column margins disagree",
                min_error_under_margins=None,
                witness_under_margins=None,
                min_error_without_fixed=None,
                witness_without_fixed=None,
            )
            raise RoundingConflict("row and column margins disagree", detail)

    if _combination_size(effective_sets) > MAX_ENUMERATION:
        raise BulletinError("candidate space too large for exact controlled rounding")

    feasible, feasible_values = _search(
        effective_sets, true_flat, len(labels_r), len(labels_c),
        row_targets, column_targets, max_error=plan.max_error,
    )
    if feasible is None:
        marginal_eff, marginal_eff_values = _search(
            effective_sets, true_flat, len(labels_r), len(labels_c),
            row_targets, column_targets, max_error=None,
        )
        marginal_all, marginal_all_values = _search(
            full_sets, true_flat, len(labels_r), len(labels_c),
            row_targets, column_targets, max_error=None,
        )
        if marginal_eff is None and marginal_all is None:
            reason = "no table satisfies the held row and column margins"
        elif plan.max_error is None:
            reason = "no admissible table"
        else:
            reason = "no admissible table within the total error budget"
        detail = _conflict_detail(
            true_matrix,
            full_sets,
            labels_r,
            labels_c,
            row_targets,
            column_targets,
            plan,
            reason=reason,
            min_error_under_margins=marginal_eff[0] if marginal_eff else None,
            witness_under_margins=_row_major(marginal_eff_values, len(labels_c))
            if marginal_eff_values
            else None,
            min_error_without_fixed=marginal_all[0] if marginal_all else None,
            witness_without_fixed=_row_major(marginal_all_values, len(labels_c))
            if marginal_all_values
            else None,
        )
        raise RoundingConflict(reason, detail)

    total_error, best_values = feasible
    values_matrix = _row_major(best_values, len(labels_c))
    error_matrix = [
        [abs(values_matrix[i][j] - true_matrix[i][j]) for j in range(len(labels_c))]
        for i in range(len(labels_r))
    ]
    row_totals = [sum(values_matrix[i]) for i in range(len(labels_r))]
    column_totals = [
        sum(values_matrix[i][j] for i in range(len(labels_r)))
        for j in range(len(labels_c))
    ]

    return {
        "schema": "duty-tape.bulletin-rounding/v1",
        "base": plan.base,
        "rows": labels_r,
        "columns": labels_c,
        "values": values_matrix,
        "cell_errors": error_matrix,
        "total_error": total_error,
        "max_error": plan.max_error,
        "row_totals": row_totals,
        "column_totals": column_totals,
        "true_counts": true_matrix,
        "fixed_cells": [
            {"row": labels_r[i], "column": labels_c[j], "value": value}
            for (i, j), value in sorted(plan.fixed_cells.items())
        ],
    }


def _combination_size(candidate_sets: Sequence[Sequence[int]]) -> int:
    size = 1
    for values in candidate_sets:
        size *= len(values)
    return size


def _search(
    candidate_sets: Sequence[Sequence[int]],
    true_flat: Sequence[int],
    row_count: int,
    column_count: int,
    row_targets: Sequence[Optional[int]],
    column_targets: Sequence[Optional[int]],
    *,
    max_error: Optional[int],
) -> Tuple[Optional[Tuple[int, Tuple[int, ...]]], Optional[List[int]]]:
    best: Optional[Tuple[int, Tuple[int, ...]]] = None
    best_values: Optional[List[int]] = None
    for choice in product(*candidate_sets):
        matrix = _row_major(choice, column_count)
        if any(
            target is not None and sum(matrix[i]) != target
            for i, target in enumerate(row_targets)
        ):
            continue
        if any(
            target is not None
            and sum(matrix[i][j] for i in range(row_count)) != target
            for j, target in enumerate(column_targets)
        ):
            continue
        error = sum(abs(value - true) for value, true in zip(choice, true_flat))
        if max_error is not None and error > max_error:
            continue
        key = (error, tuple(choice))
        if best is None or key < best:
            best = key
            best_values = list(choice)
    return best, best_values


def _conflict_detail(
    true_matrix: List[List[int]],
    candidate_sets: List[List[int]],
    labels_r: List[str],
    labels_c: List[str],
    row_targets: List[Optional[int]],
    column_targets: List[Optional[int]],
    plan: RoundPlan,
    *,
    reason: str,
    min_error_under_margins: Optional[int],
    witness_under_margins: Optional[List[List[int]]],
    min_error_without_fixed: Optional[int],
    witness_without_fixed: Optional[List[List[int]]],
) -> Dict[str, Any]:
    cells = []
    index = 0
    for i, row_label in enumerate(labels_r):
        for j, column_label in enumerate(labels_c):
            values = candidate_sets[index]
            cells.append(
                {
                    "row": row_label,
                    "column": column_label,
                    "true_count": true_matrix[i][j],
                    "candidates": sorted(
                        (
                            {"multiple": value, "abs_error": abs(value - true_matrix[i][j])}
                            for value in values
                        ),
                        key=lambda item: item["multiple"],
                    ),
                    "fixed": plan.fixed_cells.get((i, j)),
                    "min": plan.min_cells.get((i, j)),
                    "free": (i, j) in plan.free_cells,
                }
            )
            index += 1
    detail = {
        "schema": "duty-tape.bulletin-conflict/v1",
        "reason": reason,
        "base": plan.base,
        "rows": labels_r,
        "columns": labels_c,
        "row_targets": row_targets,
        "column_targets": column_targets,
        "max_error": plan.max_error,
        "min_error_under_margins": min_error_under_margins,
        "least_error_witness_under_fixed": witness_under_margins,
        "min_error_without_fixed": min_error_without_fixed,
        "least_error_witness_without_fixed": witness_without_fixed,
        "cells": cells,
        "agreement_digest": plan.digest(),
    }
    detail["conflict_digest"] = sha256_bytes(canonical_bytes(detail))
    return detail


# --------------------------------------------------------------------------
# publication desk: signed editions + page + appeals + addenda


class BulletinDesk:
    """Sign, store and query private-bulletin editions beside the duty terminal."""

    SCHEMA = "duty-tape.bulletin-edition/v1"

    def __init__(
        self,
        root: str | Path,
        *,
        sealer: Optional[TestSealer] = None,
        clock: Callable[[], str] = utc_now,
    ) -> None:
        self.root = Path(root)
        self.dir = self.root / "bulletin"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.page_path = self.dir / "publication.jsonl"
        self.appeal_path = self.dir / "appeal-index.jsonl"
        self.addenda_path = self.dir / "addenda.jsonl"
        self.sealer = sealer or TestSealer()
        self.clock = clock

    # -- page ---------------------------------------------------------------

    def _read_jsonl(self, path: Path) -> List[Dict[str, Any]]:
        if not path.exists():
            return []
        with path.open("r", encoding="utf-8") as handle:
            out = []
            for line in handle:
                line = line.strip()
                if line:
                    out.append(json.loads(line))
            return out

    def _append_jsonl(self, path: Path, record: Dict[str, Any]) -> None:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()

    def editions(self) -> List[Dict[str, Any]]:
        return self._read_jsonl(self.page_path)

    def published_editions(self) -> List[Dict[str, Any]]:
        return [e for e in self.editions() if e.get("status") == "published"]

    def latest(self) -> Optional[Dict[str, Any]]:
        published = self.published_editions()
        if not published:
            return None
        return max(published, key=lambda e: int(e["edition"]))

    def edition(self, number: int) -> Dict[str, Any]:
        for record in self.published_editions():
            if int(record["edition"]) == int(number):
                return record
        raise BulletinError(f"no published bulletin edition {number}")

    def _payload(self, record: Dict[str, Any]) -> Dict[str, Any]:
        return {k: v for k, v in record.items() if k not in {"record_digest", "receipt"}}

    def _verify_record(self, record: Dict[str, Any]) -> Dict[str, Any]:
        payload = self._payload(record)
        digest = sha256_bytes(canonical_bytes(payload))
        if record.get("record_digest") != digest:
            raise BulletinError(
                f"bulletin edition {record.get('edition')} failed its record digest"
            )
        receipt = record.get("receipt")
        if not isinstance(receipt, dict):
            raise BulletinError("bulletin edition has no sealer receipt")
        sealed = self.sealer.verify(receipt)
        if sealed.get("edition") != record.get("edition"):
            raise BulletinError("bulletin receipt is for a different edition")
        if sealed.get("record_digest") != digest:
            raise BulletinError("bulletin receipt is for a different record")
        return payload

    def verify_page(self) -> Dict[str, Any]:
        previous = 0
        for record in self.editions():
            if record.get("status") != "published":
                continue
            self._verify_record(record)
            number = int(record["edition"])
            if number != previous + 1:
                raise BulletinError("bulletin edition numbers are not contiguous")
            previous = number
        return {"editions": previous, "valid": True}

    # -- signing -----------------------------------------------------------

    def publish(
        self,
        census: Census,
        plan: RoundPlan,
        *,
        batch: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Attempt to sign one edition.

        Returns an outcome with ``status`` of ``published``/``held``/``conflict``.
        A held or conflicted contract leaves the page untouched (待议).
        """
        if census.held:
            return {
                "status": "held",
                "edition": None,
                "reasons": list(census.reasons),
                "detail": "census is held; edition remains pending review",
            }
        if not plan.is_signed():
            return {
                "status": "held",
                "edition": None,
                "reasons": ["edition agreement is not fully signed"],
                "detail": "edition agreement signatures are incomplete",
            }

        try:
            result = round_matrix(census, plan)
        except RoundingConflict as conflict:
            return {
                "status": "conflict",
                "edition": None,
                "reasons": [str(conflict)],
                "conflict": conflict.detail,
            }

        batch_id = batch or census.batch
        edition_number = self._next_edition_number()
        payload: Dict[str, Any] = {
            "schema": self.SCHEMA,
            "status": "published",
            "edition": edition_number,
            "batch": batch_id,
            "published_at": self.clock(),
            "base": result["base"],
            "rows": result["rows"],
            "columns": result["columns"],
            "values": result["values"],
            "row_totals": result["row_totals"],
            "column_totals": result["column_totals"],
            "published_total": sum(result["row_totals"]),
            "census_digest": census.digest(),
            "agreement_digest": plan.digest(),
        }
        record_digest = sha256_bytes(canonical_bytes(payload))
        payload["record_digest"] = record_digest
        payload["receipt"] = self.sealer.seal(
            {
                "schema": "duty-tape.bulletin-edition-receipt/v1",
                "edition": edition_number,
                "batch": batch_id,
                "record_digest": record_digest,
                "census_digest": census.digest(),
                "agreement_digest": plan.digest(),
            }
        )
        self._append_jsonl(self.page_path, payload)
        self._append_appeals(census, edition_number, batch_id)
        return {"status": "published", "edition": edition_number, "record": payload}

    def _next_edition_number(self) -> int:
        published = self.published_editions()
        if not published:
            return 1
        return max(int(record["edition"]) for record in published) + 1

    def _append_appeals(self, census: Census, edition: int, batch: str) -> None:
        for pid, info in sorted(census.identities.items()):
            shift, zone = census.cell_of[pid]
            self._append_jsonl(
                self.appeal_path,
                {
                    "schema": "duty-tape.bulletin-appeal-index/v1",
                    "person_id": pid,
                    "name": info.get("name", ""),
                    "abbr": info.get("abbr", ""),
                    "batch": batch,
                    "edition": edition,
                    "primary_shift": shift,
                    "primary_zone": zone,
                    "recorded_at": self.clock(),
                },
            )

    # -- appeals -----------------------------------------------------------

    def resolve_appeal(
        self,
        person_id_or_name: str,
        *,
        authorized: bool = False,
        batch: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Explain an authorised appellant's primary shift / edition."""
        if not authorized:
            raise InternalOnly("appeal records require an authorised appellant process")
        query = person_id_or_name.strip()
        records = self._read_jsonl(self.appeal_path)
        matches = [r for r in records if r.get("person_id") == query]
        if not matches:
            folded = query.casefold()
            matches = [r for r in records if (r.get("name") or "").strip().casefold() == folded]
            if len({r.get("person_id") for r in matches}) > 1:
                raise BulletinError("same-name appeal is ambiguous; use the signed person_id")
        if batch is not None:
            matches = [r for r in matches if r.get("batch") == batch]
        if not matches:
            raise BulletinError(f"no appeal record matches {person_id_or_name!r}")
        record = max(matches, key=lambda r: int(r["edition"]))
        return {
            "person_id": record["person_id"],
            "name": record.get("name", ""),
            "batch": record["batch"],
            "edition": int(record["edition"]),
            "primary_shift": record["primary_shift"],
            "primary_zone": record["primary_zone"],
            "explanation": (
                f"primary shift {record['primary_shift']} in locker zone "
                f"{record['primary_zone']} is published in edition {record['edition']}"
            ),
        }

    # -- supplements -------------------------------------------------------

    def addendum(self, edition: int, *, note: str, signed_by: str) -> Dict[str, Any]:
        """Append a later supplement without rewriting the published edition."""
        original = self.edition(edition)
        if not signed_by or not signed_by.strip():
            raise BulletinError("addendum must be signed")
        record: Dict[str, Any] = {
            "schema": "duty-tape.bulletin-addendum/v1",
            "edition": int(edition),
            "original_record_digest": original["record_digest"],
            "note": note,
            "signed_by": signed_by,
            "recorded_at": self.clock(),
        }
        record["receipt"] = self.sealer.seal(
            {
                "schema": "duty-tape.bulletin-addendum-receipt/v1",
                "edition": int(edition),
                "original_record_digest": original["record_digest"],
                "note": note,
                "signed_by": signed_by,
            }
        )
        self._append_jsonl(self.addenda_path, record)
        # The original edition on the page is untouched.
        return record

    def addenda(self, edition: Optional[int] = None) -> List[Dict[str, Any]]:
        records = self._read_jsonl(self.addenda_path)
        if edition is not None:
            records = [r for r in records if int(r["edition"]) == int(edition)]
        return records


__all__ = [
    "AgreementError",
    "BulletinDesk",
    "BulletinError",
    "Census",
    "CensusError",
    "InternalOnly",
    "RoundPlan",
    "RoundingConflict",
    "build_census",
    "census_from_terminal",
    "round_matrix",
    "worksheet_rows",
]

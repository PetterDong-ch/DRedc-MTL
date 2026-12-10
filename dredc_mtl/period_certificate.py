"""Discover candidate PDS blocks and prove periodic SCC phase closure.

PDS proposes a compact representation. The certificates below check both
closure and derivability, since a closed periodic set may be larger than the
least closure of the phase.
"""

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from math import gcd, lcm


@dataclass(frozen=True)
class StationaryTail:
    """Inclusive boundary and common period of all immutable phase inputs.

    The boundary starts the homogeneous ray in the relevant direction. The
    caller certifies old truth, lower inputs, seeds and any counter gate.
    """

    boundary: Decimal
    period: Decimal


def _clip(author, dataset, window):
    result = {}
    interval = author.Interval
    for predicate, rows in dataset.items():
        for key, row in rows.items():
            parts = interval.list_intersection(list(row), [window]) if row else []
            if parts:
                result.setdefault(predicate, {})[key] = parts
    return result


def _subset(author, left, right):
    interval = author.Interval
    for predicate, rows in left.items():
        target = right.get(predicate, {})
        for key, row in rows.items():
            if row and interval.diff_list_incre(list(row), list(target.get(key, ()))):
                return False
    return True


def _first_copy(author, read_known, proposal, direction, period, boundary, length, halo, step, max_steps):
    interval = author.Interval
    seam = period.left_value if direction < 0 else period.right_value
    static_start = seam - direction * halo
    if direction * (static_start - boundary) < 0:
        return False

    if direction < 0:
        known_window = interval(seam, seam + halo, False, False)
        next_window = interval(seam - length, seam, False, True)
    else:
        known_window = interval(seam - halo, seam, False, False)
        next_window = interval(seam, seam + length, True, False)
    known = proposal.read(known_window)
    if not _subset(author, known, read_known(known_window)):
        return False

    target = proposal.read(next_window)
    if author.dataset_is_empty(target):
        return True
    derived = {}
    for _ in range(max_steps):
        inputs = author.dataset_union(known, derived)
        generated = _clip(author, step(inputs, next_window), next_window)
        if not _subset(author, generated, target):
            return False
        if _subset(author, generated, derived):
            return False
        derived = author.dataset_union(derived, generated)
        if _subset(author, target, derived):
            return True
    return False


def _common_length(*lengths):
    fractions = [Fraction(length) for length in lengths]
    numerator = lcm(*(value.numerator for value in fractions))
    denominator = gcd(*(value.denominator for value in fractions))
    return Decimal(numerator) / Decimal(denominator)


def certify_periodic_closure(author, accumulated, proposal, periods, tails, halo, step, *, max_steps=64):
    """Certify the least phase closure from coverage already proven by the phase.

    `accumulated` is either an explicit finite subset or a periodic view with
    `.rows`, `.periods`, and `.read(window)`. Every fact it denotes has
    already been proven by this phase.
    `proposal.read(window)` returns its proposed unfolding, with the supplied
    canonical periods. A missing proposed period means that side stays finite.
    `tails` describes both stable input rays, even if their immutable inputs
    are eventually empty. A side's proposed period must be a multiple of the
    corresponding input period.

    `step(local_world, target_window)` computes the monotone phase operator
    (including immutable seeds) within its target using the supplied phase
    facts and fixed background. Inputs beyond the target's `halo` cannot
    matter. Outside the supplied local world, phase facts are absent.
    """
    halo = Decimal(halo)
    if not any(periods) or not halo.is_finite() or halo < 0:
        return False
    if any(not tail.period.is_finite() or tail.period <= 0 or not tail.boundary.is_finite() for tail in tails):
        return False
    if getattr(proposal, "periods", periods) != periods:
        return False
    endpoints = [tail.boundary for tail in tails]
    if hasattr(accumulated, "read"):
        known_periods = accumulated.periods
        read_known = accumulated.read
        known_rows = accumulated.rows
    else:
        known_periods = (None, None)
        known_rows = accumulated

        def read_known(window):
            return _clip(author, known_rows, window)

        # A plain map is the legacy finite-witness API. Periodic views can
        # represent constant rays with raw infinite intervals instead.
        if any(not value.is_finite() for entities in known_rows.values() for row in entities.values()
               for span in row for value in (span.left_value, span.right_value)):
            return False

    for data in (known_rows, getattr(proposal, "rows", {})):
        for entities in data.values():
            for row in entities.values():
                for span in row:
                    endpoints.extend(value for value in (span.left_value, span.right_value) if value.is_finite())
    if all(periods) and periods[0].right_value > periods[1].left_value:
        return False

    lengths = []
    compare_lengths = []
    for direction, period, known_period, tail in zip((-1, 1), periods, known_periods, tails, strict=True):
        known_length = tail.period
        if known_period is not None:
            if not known_period.left_value.is_finite() or not known_period.right_value.is_finite():
                return False
            known_length = known_period.right_value - known_period.left_value
            if known_length <= 0:
                return False
            endpoints.extend((known_period.left_value, known_period.right_value))
        if period is None:
            lengths.append(tail.period)
            compare_lengths.append(_common_length(known_length, tail.period))
            continue
        if not period.left_value.is_finite() or not period.right_value.is_finite():
            return False
        if (period.left_open, period.right_open) != (direction > 0, direction < 0):
            return False
        length = period.right_value - period.left_value
        if length <= 0 or Fraction(length) % Fraction(tail.period):
            return False
        endpoints.extend((period.left_value, period.right_value))
        lengths.append(length)
        compare_lengths.append(_common_length(known_length, length, tail.period))

    # Every input/output is periodic on each far ray. A complete output
    # period beyond all seams and read margins covers each such ray.
    interval = author.Interval
    lower = min(endpoints) - halo - compare_lengths[0]
    upper = max(endpoints) + halo + compare_lengths[1]
    window = interval(lower, upper, False, False)
    proposed = proposal.read(window)
    known = read_known(window)
    if not _subset(author, known, proposed):
        return False
    left, right = periods
    core = interval(left.left_value if left is not None else lower,
                    right.right_value if right is not None else upper, False, False)
    if not _subset(author, _clip(author, proposed, core), known):
        return False
    inputs = proposal.read(interval(lower - halo, upper + halo, False, False))
    if not _subset(author, _clip(author, step(inputs, window), window), proposed):
        return False

    # Derive the first missing tile from the real accumulated context. Its
    # finite derivation replays by translation to prove every copy thereafter.
    # The two sides are proven independently without assuming either ray.
    for direction, period, tail, length in zip((-1, 1), periods, tails, lengths, strict=True):
        if period is None:
            continue
        ray_sample = (interval(lower, period.left_value, False, False) if direction < 0
                      else interval(period.right_value, upper, False, False))
        if _subset(author, _clip(author, proposed, ray_sample), known):
            continue
        if not _first_copy(author, read_known, proposal, direction, period, tail.boundary, length, halo,
                           step, max_steps):
            return False
    return True

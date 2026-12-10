"""Exact interval views for SCC-local finite and periodic operations."""

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from functools import cached_property
from math import ceil, floor, gcd, lcm

from meteor_reasoner.classes.interval import Interval
from meteor_reasoner.materialization.coalesce import coalescing

from .support_deltas import difference


NEGATIVE_INFINITY = Decimal("-Infinity")
POSITIVE_INFINITY = Decimal("Infinity")
ZERO = Decimal(0)


def period_length(period):
    if not period.left_value.is_finite() or not period.right_value.is_finite():
        raise ValueError("a period must have finite endpoints")
    length = period.right_value - period.left_value
    if length <= ZERO:
        raise ValueError("a period must have positive length")
    return length


def common_period(periods):
    lengths = [Fraction(period_length(period)) for period in periods if period is not None]
    if not lengths:
        return ZERO
    numerator = lcm(*(length.numerator for length in lengths))
    denominator = gcd(*(length.denominator for length in lengths))
    return Decimal(numerator) / Decimal(denominator)


def _replicas(pattern, period, direction, window):
    if not pattern:
        return []
    if pattern == [period] and not (period.left_open and period.right_open):
        if direction < 0:
            extension = Interval(NEGATIVE_INFINITY, period.left_value, True, period.right_open)
        else:
            extension = Interval(period.right_value, POSITIVE_INFINITY, period.left_open, True)
        part = Interval.intersection(extension, window)
        return [part] if part is not None else []

    length = period_length(period)
    step = Fraction(length)
    lower = Fraction(window.left_value) if window.left_value.is_finite() else None
    upper = Fraction(window.right_value) if window.right_value.is_finite() else None
    if (direction < 0 and lower is None) or (direction > 0 and upper is None):
        raise ValueError("a nonconstant periodic tail needs a finite read bound")
    result = []
    for span in pattern:
        first = ceil((lower - Fraction(span.right_value)) / step) if lower is not None else 1
        last = floor((upper - Fraction(span.left_value)) / step) if upper is not None else -1
        if direction < 0:
            last = min(last, -1)
        else:
            first = max(first, 1)
        for index in range(first, last + 1):
            offset = length * index
            moved = Interval(span.left_value + offset, span.right_value + offset,
                             span.left_open, span.right_open)
            part = Interval.intersection(moved, window)
            if part is not None:
                result.append(part)
    return result


def _clip_row(row, window):
    return [
        part for span in row
        if (span.right_value >= window.left_value and span.left_value <= window.right_value
            and (part := Interval.intersection(span, window)) is not None)
    ]


@dataclass(frozen=True)
class PeriodicWorld:
    """Store absolute intervals plus optional tiles unfolded to the left and right."""

    rows: dict
    periods: tuple = (None, None)

    @cached_property
    def _extent(self):
        low, high = POSITIVE_INFINITY, NEGATIVE_INFINITY
        left_ray = right_ray = False
        for entities in self.rows.values():
            for spans in entities.values():
                for span in spans:
                    left_ray |= span.left_value == NEGATIVE_INFINITY
                    right_ray |= span.right_value == POSITIVE_INFINITY
                    for endpoint in (span.left_value, span.right_value):
                        if endpoint.is_finite():
                            low, high = min(low, endpoint), max(high, endpoint)
        for period in self.periods:
            if period is not None:
                period_length(period)
                low = min(low, period.left_value)
                high = max(high, period.right_value)
        return low, high, left_ray, right_ray

    @property
    def bounds(self):
        low, high, _, _ = self._extent
        return (low, high) if low <= high else (ZERO, ZERO)

    def read(self, window, *, keys=None):
        """Return explicit coverage and exactly the period copies intersecting the window."""
        left, right = self.periods
        active = []
        if left is not None and window.left_value <= left.left_value:
            active.append((-1, left))
        if right is not None and window.right_value >= right.right_value:
            active.append((1, right))
        result = {}
        for predicate in self.rows if keys is None else keys:
            entities = self.rows.get(predicate, {})
            wanted = entities if keys is None else keys[predicate]
            selected = {}
            for entity in wanted:
                row = entities.get(entity)
                if not row:
                    continue
                if len(row) == 1 and not active:
                    part = Interval.intersection(row[0], window)
                    if part is not None:
                        selected[entity] = [part]
                    continue
                spans = _clip_row(row, window)
                for direction, period in active:
                    parts = _clip_row(row, period)
                    spans.extend(_replicas(coalescing(parts), period, direction, window))
                if spans:
                    selected[entity] = coalescing(spans)
            if selected:
                result[predicate] = selected
        return result


def trim_empty_tiles(view):
    """Drop a period when none of its absolute rows contributes a replica."""
    periods = tuple(
        period if period is not None and any(
            _clip_row(row, period) for entities in view.rows.values() for row in entities.values()
        ) else None
        for period in view.periods
    )
    return view if periods == view.periods else PeriodicWorld(view.rows, periods)


def domain(author, views, halo=0):
    """Cover finite input and a complete common tile beyond each periodic seam."""
    views = tuple(views)
    halo = Decimal(halo)
    if not halo.is_finite() or halo < ZERO:
        raise ValueError("the temporal read margin must be finite and nonnegative")
    extents = [view._extent for view in views]
    bounds = [(low, high) for low, high, _, _ in extents if low <= high]
    low = min((pair[0] for pair in bounds), default=ZERO) - halo
    high = max((pair[1] for pair in bounds), default=ZERO) + halo
    left_length, right_length = (
        common_period(view.periods[side] for view in views) for side in (0, 1)
    )
    interval = author.Interval
    left = interval(low - left_length, low, False, True) if left_length else None
    right = interval(high, high + right_length, True, False) if right_length else None
    lower = left.left_value if left else NEGATIVE_INFINITY if any(e[2] for e in extents) else low
    upper = right.right_value if right else POSITIVE_INFINITY if any(e[3] for e in extents) else high
    return interval(lower, upper, lower == NEGATIVE_INFINITY, upper == POSITIVE_INFINITY), (left, right)


def merge_rows(author, *worlds):
    """Merge finite row maps, coalescing each combined entity once."""
    result = {}
    for world in worlds:
        for predicate, entities in world.items():
            for entity, spans in entities.items():
                if spans:
                    result.setdefault(predicate, {}).setdefault(entity, []).extend(spans)
    for entities in result.values():
        for entity, spans in entities.items():
            entities[entity] = author.coalescing(spans)
    return result


def difference_rows(before, after):
    """Subtract finite row maps without mutating the inputs."""
    result = {}
    for predicate, entities in before.items():
        other = after.get(predicate, {})
        for entity, spans in entities.items():
            removed = other.get(entity)
            if removed:
                spans = difference(coalescing(list(spans)), coalescing(list(removed)))
            if spans:
                result.setdefault(predicate, {})[entity] = list(spans)
    return result


def intersect_rows(author, before, after):
    """Intersect two finite row maps, retaining open and closed endpoints."""
    result = {}
    for predicate, entities in before.items():
        other = after.get(predicate, {})
        for entity, spans in entities.items():
            if spans and (on_right := other.get(entity)):
                common = author.Interval.list_intersection(
                    author.coalescing(list(spans)), author.coalescing(list(on_right)),
                )
                if common:
                    result.setdefault(predicate, {})[entity] = common
    return result


def combine_views(author, left, right, operation):
    """Apply a set operation inside a common domain and retain the output tiles."""
    window, periods = domain(author, (left, right))
    before, after = left.read(window), right.read(window)
    if callable(operation):
        rows = operation(before, after)
    elif operation == "union":
        rows = merge_rows(author, before, after)
    elif operation in ("intersect", "intersection"):
        rows = intersect_rows(author, before, after)
    elif operation == "difference":
        rows = difference_rows(before, after)
    else:
        raise ValueError(f"unknown periodic set operation {operation!r}")
    return PeriodicWorld(rows, periods)

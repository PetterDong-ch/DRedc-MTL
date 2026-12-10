"""Pointwise support counts stored as absolute endpoint events and periodic tiles."""

from bisect import bisect_right
from dataclasses import dataclass
from decimal import Decimal, localcontext
from fractions import Fraction
from functools import cached_property
from itertools import accumulate, groupby
from typing import Mapping

from meteor_reasoner.classes.interval import Interval

from .persistent_counts import add_change
from .periodic_world import NEGATIVE_INFINITY, POSITIVE_INFINITY, _replicas


def _append_segment(result, span, count):
    if result and result[-1][1] == count:
        combined = Interval.union(result[-1][0], span)
        if combined is not None:
            result[-1] = (combined, count)
            return
    result.append((span, count))


@dataclass(frozen=True)
class CountRow:
    """Read a count row without updating its events or its representative tiles.

    Events use the CountTable convention: (time, False) changes the count at
    the point and (time, True) changes it immediately after the point. A left
    tile is [a,b) and repeats before a. A right tile is (a,b] and repeats after
    b. A row can hold signed deltas as well as nonnegative support counts.
    """

    events: Mapping[tuple[Decimal, bool], int]
    periods: tuple[Interval | None, Interval | None] = (None, None)

    @cached_property
    def _locations(self):
        return tuple(sorted(self.events))

    @cached_property
    def _totals(self):
        return (0, *accumulate(self.events[key] for key in self._locations))

    @cached_property
    def _core(self):
        left, right = self.periods
        return Interval(
            left.left_value if left is not None else NEGATIVE_INFINITY,
            right.right_value if right is not None else POSITIVE_INFINITY,
            left is None, right is None,
        )

    @cached_property
    def _stored(self):
        result = []
        active = 0
        previous = None
        for endpoint, locations in groupby(self._locations, key=lambda key: key[0]):
            if active:
                _append_segment(result, Interval(previous, endpoint, True, True), active)
            changes = {after: self.events[endpoint, after] for _, after in locations}
            point = active + changes.get(False, 0)
            if point and endpoint.is_finite():
                _append_segment(result, Interval(endpoint, endpoint, False, False), point)
            active = point + changes.get(True, 0)
            previous = endpoint
        if active:
            raise ValueError("inconsistent endpoint event row")
        return tuple(result)

    @cached_property
    def _patterns(self):
        patterns = []
        for period in self.periods:
            by_count = {}
            if period is not None:
                for span, count in self._stored:
                    part = Interval.intersection(span, period)
                    if part is not None:
                        by_count.setdefault(count, []).append(part)
            patterns.append(by_count)
        return tuple(patterns)

    def value(self, time):
        """Return the exact count at a finite time, including on a tile seam."""
        left, right = self.periods
        if left is not None and time < self._core.left_value:
            period, right_closed = left, False
        elif right is not None and time > self._core.right_value:
            period, right_closed = right, True
        else:
            return self._totals[bisect_right(self._locations, (time, False))]
        origin = Fraction(period.left_value)
        length = Fraction(period.right_value) - origin
        residue = (Fraction(time) - origin) % length
        phase = origin + (length if right_closed and residue == 0 else residue)
        return self._totals[bisect_right(self._locations, (phase, False))]

    def read(self, window):
        """Return ordered nonzero (interval, count) pairs clipped to a window."""
        if not self.events:
            return ()
        core_window = Interval.intersection(self._core, window)
        parts = []
        if core_window is not None:
            for span, count in self._stored:
                part = Interval.intersection(span, core_window)
                if part is not None:
                    parts.append((part, count))
        for index, direction in enumerate((-1, 1)):
            period = self.periods[index]
            if period is None or (direction < 0 and window.left_value >= period.left_value
                                  or direction > 0 and window.right_value <= period.right_value):
                continue
            # Offsets may be vastly larger than the stored tile endpoints.
            # Use sufficient Decimal precision to preserve all original digits.
            values = [period.left_value, period.right_value]
            values.extend(value for value in (window.left_value, window.right_value)
                          if value.is_finite())
            pattern = self._patterns[index]
            values.extend(value for spans in pattern.values() for span in spans
                          for value in (span.left_value, span.right_value))
            precision = max(value.adjusted() for value in values) - min(
                value.as_tuple().exponent for value in values
            ) + 3
            with localcontext() as context:
                context.prec = max(context.prec, precision)
                for count, spans in pattern.items():
                    parts.extend((span, count) for span in _replicas(spans, period, direction, window))
        result = []
        for span, count in sorted(parts, key=lambda item: (item[0].left_value, item[0].left_open)):
            _append_segment(result, span, count)
        return tuple(result)

    def read_events(self, window):
        """Encode the clipped count segments as a balanced signed event row."""
        if not self.events:
            return self.events
        if (window.left_value >= self._core.left_value
                and window.right_value <= self._core.right_value
                and (window.left_value, window.left_open) <= self._locations[0]
                and (window.right_value, not window.right_open) >= self._locations[-1]):
            return self.events
        result = {}
        for span, count in self.read(window):
            add_change(result, (span.left_value, span.left_open), count)
            add_change(result, (span.right_value, not span.right_open), -count)
        return result

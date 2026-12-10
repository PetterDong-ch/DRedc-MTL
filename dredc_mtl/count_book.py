"""Exact copy-on-write support counters for an SCC across materialization updates."""

from dataclasses import dataclass
from decimal import Decimal
from time import perf_counter

from . import backend, evaluation, operations as ops
from .persistent_counts import CountTable, add_change, graph_events
from .count_series import CountRow
from .periodic_world import PeriodicWorld, domain, trim_empty_tiles


ZERO = Decimal(0)


@dataclass(frozen=True)
class Geometry:
    window: object
    periods: tuple
    _extent: tuple

    @classmethod
    def covering(cls, views, halo=0):
        views = tuple(views)
        window, periods = domain(backend, views, halo)
        endpoints = [point for view in views for point in view._extent[:2] if point.is_finite()]
        endpoints.extend(point for point in (window.left_value, window.right_value) if point.is_finite())
        return cls(window, periods, (min(endpoints, default=ZERO), max(endpoints, default=ZERO),
                                    not window.left_value.is_finite(), not window.right_value.is_finite()))

    @classmethod
    def archived(cls, count_domain, world):
        interval = backend.Interval
        left = (interval(count_domain.lower, count_domain.lower + count_domain.left_length, False, True)
                if count_domain.lower is not None else None)
        right = (interval(count_domain.upper - count_domain.right_length, count_domain.upper, True, False)
                 if count_domain.upper is not None else None)
        low, high = world.bounds
        if left is not None:
            low = min(low, left.left_value)
        if right is not None:
            high = max(high, right.right_value)
        return cls(count_domain.window(interval), (left, right), (low, high, *world._extent[2:]))

    def accepts_finite(self, low, high):
        left, right = self.periods
        a, b, left_ray, right_ray = self._extent
        return ((left_ray or a <= low) and (right_ray or high <= b)
                and (left is None or left.right_value < low)
                and (right is None or high < right.left_value))


@dataclass(frozen=True)
class _Cell:
    events: dict
    geometry: Geometry


def _check_row(events):
    running = 0
    for point in sorted(events):
        running += events[point]
        if running < 0:
            raise ValueError("a cross-batch update produced a negative support count")
    if running:
        raise ValueError("a cross-batch update produced unbalanced endpoint events")


class CountBook:
    """A processing group's counts, retaining untouched rows in their own phase."""

    def __init__(self, events, geometry, default=None):
        self.events = events
        self.geometry = geometry
        self.default = geometry if default is None else default

    @classmethod
    def combine(cls, books):
        """Group disjoint predicate books while preserving each row's geometry."""
        first, *rest = books
        if not rest:
            return first
        geometry = Geometry.covering(book.geometry for book in books)
        events = graph_events()
        for book in books:
            for kind, predicates in book.events.items():
                if book.default == first.default:
                    events[kind].update(predicates)
                else:
                    events[kind].update(
                        (predicate, {key: book.cell(kind, predicate, key) for key in rows})
                        for predicate, rows in predicates.items()
                    )
        return cls(events, geometry, first.default)

    def cell(self, kind, predicate, key):
        value = self.events[kind].get(predicate, {}).get(key)
        if isinstance(value, _Cell):
            return value
        return _Cell(value or {}, self.default)

    def row(self, kind, predicate, key):
        cell = self.cell(kind, predicate, key)
        return CountRow(cell.events, cell.geometry.periods)

    def patch(self, changes, geometry, stats):
        if not any(changes.values()):
            return self
        old = self.geometry
        if any(geometry.periods) or not old.accepts_finite(*geometry._extent[:2]):
            common = Geometry.covering((old, geometry))
        else:
            common = old
        result = {kind: mapping.copy() for kind, mapping in self.events.items()}
        for kind, relations in changes.items():
            for predicate, rows in relations.items():
                merged = result[kind].get(predicate, {}).copy()
                for key, signed in rows.items():
                    if not signed:
                        continue
                    before = self.cell(kind, predicate, key)
                    if not before.events:
                        updated, scope = signed, geometry
                    elif (not any(geometry.periods)
                          and before.geometry.accepts_finite(min(signed)[0], max(signed)[0])):
                        updated, scope = before.events.copy(), before.geometry
                        for point, amount in signed.items():
                            add_change(updated, point, amount)
                    elif before.geometry == geometry:
                        updated, scope = before.events.copy(), before.geometry
                        for point, amount in signed.items():
                            add_change(updated, point, amount)
                    else:
                        scope = common
                        updated = dict(CountRow(before.events, before.geometry.periods).read_events(scope.window))
                        change = CountRow(signed, geometry.periods).read_events(scope.window)
                        for point, amount in change.items():
                            add_change(updated, point, amount)
                        stats["rebased_rows"] += 1
                    _check_row(updated)
                    if updated:
                        merged[key] = _Cell(updated, scope)
                    else:
                        merged.pop(key, None)
                    stats["touched_rows"] += 1
                if merged:
                    result[kind][predicate] = merged
                else:
                    result[kind].pop(predicate, None)
        return CountBook(result, common, self.default)

    def positive(self, kind):
        return PositiveRows(self, kind)


class PositiveRows:
    """Expose positive support coverage on demand, preserving the count domain."""

    def __init__(self, book, kind):
        self.book, self.kind = book, kind
        self.rows = book.events[kind]
        self.periods = book.geometry.periods if self.rows else (None, None)
        self._extent = book.geometry._extent if self.rows else (ZERO, ZERO, False, False)

    def read(self, window, *, keys=None):
        result = {}
        for predicate in self.rows if keys is None else keys:
            candidates = self.rows.get(predicate, {})
            for key in candidates if keys is None else keys[predicate]:
                if key not in candidates:
                    continue
                spans = [span for span, value in self.book.row(self.kind, predicate, key).read(window) if value > 0]
                if spans:
                    result.setdefault(predicate, {})[key] = backend.coalescing(spans)
        return result


def _candidate_domain(candidates, positive):
    if not any(candidates.periods) and not any(candidates._extent[2:]):
        a, b = candidates.bounds
        return backend.Interval(a, b, False, False), (None, None)
    return domain(backend, (candidates, positive))


def positive_filter(candidates, positive, *, keep):
    if not candidates.rows or not positive.rows:
        return ops._empty if keep else candidates
    window, periods = _candidate_domain(candidates, positive)
    offered = candidates.read(window) if any(periods) else candidates.rows
    support = positive.read(window, keys=offered)
    if keep:
        selected = ops.intersect_rows(backend, offered, support)
    else:
        selected = ops.difference_rows(offered, support)
    return trim_empty_tiles(PeriodicWorld(selected, periods))


def _geometry_for_changes(before, after, changed, halo):
    if all(not any((*view.periods, *view._extent[2:])) for view in changed):
        left = min(view.bounds[0] for view in changed) - halo
        right = max(view.bounds[1] for view in changed) + halo
        return Geometry(backend.Interval(left, right, False, False), (None, None), (left, right, False, False))
    return Geometry.covering((before, after, *changed), halo)


def settle(book, rules, before, after, changed, removed, added, halo, stats):
    """Apply exact differences of complete grounded supports once to this book."""
    changed = tuple(view for view in changed if view.rows)
    explicit = tuple(view for view in (removed, added) if view.rows)
    if not (changed and rules or explicit):
        return book
    began = perf_counter()
    deps = set().union(*(plan.predicates for plan, _ in rules))
    before, after = ops._project(before, deps), ops._project(after, deps)
    scope = _geometry_for_changes(before, after, (*changed, *explicit), halo)
    delta = graph_events()
    writer = CountTable((), scope.window)

    for source, sign in ((removed, -1), (added, 1)):
        for predicate, rows in source.rows.items():
            for key, spans in rows.items():
                writer.add(delta, "Cnr", predicate, key, spans, sign)
    anchors = {}
    for view in changed:
        for predicate, rows in view.rows.items():
            if predicate in deps:
                if predicate in anchors:
                    anchors[predicate] = anchors[predicate] | rows.keys()
                else:
                    anchors[predicate] = rows.keys()
    if anchors:
        worlds = evaluation._PairedFacts(*evaluation._worlds((before, after), ops._extend(scope.window, halo),
                                                deps, loss=False, shared_base=False, report=None))
        for plan, kind in rules:
            if not plan.predicates & anchors.keys():
                continue
            for change in plan.deltas(worlds, anchors):
                if change.lost:
                    writer.add(delta, kind, change.head_predicate, change.head_entity, change.lost, -1)
                if change.gained:
                    writer.add(delta, kind, change.head_predicate, change.head_entity, change.gained, 1)
                stats["grounding_changes"] += 1
    # Anchored joins may produce head intervals outside the target. CountTable
    # clips those before emitting events, so removed and added paths share the cut.
    middle = perf_counter()
    book = book.patch(delta, scope, stats)
    ended = perf_counter()
    stats["support_delta_s"] += middle - began
    stats["commit_s"] += ended - middle
    stats["maintenance_s"] += ended - began
    return book

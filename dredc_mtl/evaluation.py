"""Evaluate only the rows read by affected temporal rule instances."""

from collections.abc import Mapping
from time import perf_counter

from . import backend, operations as ops
from .periodic_world import PeriodicWorld, _clip_row, _replicas, trim_empty_tiles
from .rule_plan import PairedWorld, _RowDomain
from .support_deltas import difference


class _WindowSource:
    """Read an individual row using the same window and tile rules as PeriodicWorld."""

    def __init__(self, world, window):
        self.rows = world.rows
        self.window = window
        left, right = world.periods
        self.tails = []
        if left is not None and window.left_value <= left.left_value:
            self.tails.append((-1, left))
        if right is not None and window.right_value >= right.right_value:
            self.tails.append((1, right))

    def read(self, predicate, key):
        row = self.rows.get(predicate, {}).get(key)
        if not row:
            return []
        if len(row) == 1 and not self.tails:
            part = backend.Interval.intersection(row[0], self.window)
            return [part] if part is not None else []
        spans = _clip_row(row, self.window)
        for direction, period in self.tails:
            pattern = backend.coalescing(_clip_row(row, period))
            spans.extend(_replicas(pattern, period, direction, self.window))
        return backend.coalescing(spans) if spans else []


def _combine_row(physical, edit, loss):
    if not edit:
        return physical
    if loss:
        return list(difference(physical, edit)) if physical else []
    return backend.coalescing(physical + edit) if physical else edit


class _FactRows:
    """Resolve both sides of a grounded row once per propagation call."""

    def __init__(self, sources, loss, shared_base, report):
        self.sources = sources
        self.loss, self.shared_base = loss, shared_base
        self.report = report
        self.cache = {}

    def read(self, predicate, key):
        cache = self.cache.setdefault(predicate, {})
        if key in cache:
            return cache[key]
        started = perf_counter() if self.report is not None else None
        if self.shared_base:
            physical, previous, accepted = self.sources
            common = physical.read(predicate, key)
            pair = (_combine_row(common, previous.read(predicate, key), self.loss),
                    _combine_row(common, accepted.read(predicate, key), self.loss))
        else:
            before, after = self.sources
            pair = before.read(predicate, key), after.read(predicate, key)
        cache[key] = pair
        if self.report is not None:
            self.report["row_reads"] += 1
            self.report["view_s"] += perf_counter() - started
        return pair


class _Relation(Mapping):
    """Exact interval lookups with separate candidate keys for the join."""

    def __init__(self, facts, predicate, side, key_sets):
        self.facts, self.predicate, self.side = facts, predicate, side
        self.key_sets = key_sets

    def get(self, key, default=None):
        for keys in self.key_sets:
            if key in keys:
                row = self.facts.read(self.predicate, key)[self.side]
                return row or default
        return default

    def __getitem__(self, key):
        row = self.get(key)
        if row is not None:
            return row
        raise KeyError(key)

    def __contains__(self, key):
        return self.get(key) is not None

    def __iter__(self):
        for key in _keys(self.key_sets):
            if key in self:
                yield key

    def __len__(self):
        return sum(1 for _ in self)


def _keys(key_sets):
    previous = []
    for keys in key_sets:
        if keys and not any(keys is earlier for earlier in previous):
            for key in keys:
                if not any(key in earlier for earlier in previous):
                    yield key
            previous.append(keys)


class _LazyDomain(_RowDomain):
    """Index possible keys only. Membership in either side still checks the read window."""

    def __init__(self, relations, candidate_keys):
        self.relations = relations
        self.candidate_keys = candidate_keys
        self.size = sum(map(len, candidate_keys))
        self.columns = {}

    def keys(self):
        return _keys(self.candidate_keys)


class _Facts(dict):
    def __init__(self, relations, candidate_keys):
        super().__init__(relations)
        self.candidate_keys = candidate_keys


class _PairedFacts(PairedWorld):
    def relation(self, predicate):
        if predicate not in self._domains:
            rows = tuple(world.get(predicate, {}) for world in self.worlds)
            self._domains[predicate] = _LazyDomain(rows, self.before.candidate_keys.get(predicate, ()))
        return self._domains[predicate]


def _join(plans, before, after, window, *, loss, anchors):
    """Enumerate each changed grounding and keep its exact lost/gained coverage."""
    if not anchors:
        return {}
    paired = _PairedFacts(before, after)
    output = {}
    for plan in plans:
        if not plan.predicates & anchors.keys():
            continue
        for change in plan.deltas(paired, anchors):
            row = ops._clip(change.lost if loss else change.gained, window)
            ops._put(output, change.head_predicate, change.head_entity, row)
    return ops._coalesce(output)


def _distinct_key_sets(sources, predicate):
    selected = []
    for source in sources:
        rows = source.rows.get(predicate)
        if rows and not any(rows is other for other in selected):
            selected.append(rows)
    return tuple(selected)


def _worlds(views, read, predicates, *, loss, shared_base, report):
    sources = tuple(_WindowSource(view, read) for view in views)
    facts = _FactRows(sources, loss, shared_base, report)
    if shared_base:
        physical, previous, accepted = sources
        # A deletion cannot create a row. Insertion may add a key.
        sides = ((physical,), (physical,)) if loss else ((physical, previous), (physical, accepted))
    else:
        sides = ((sources[0],), (sources[1],))
    candidates = {p: _distinct_key_sets(sources[:1] if shared_base and loss else sources, p)
                  for p in predicates}
    return tuple(_Facts({p: _Relation(facts, p, side, _distinct_key_sets(inputs, p))
                         for p in predicates if candidates[p]}, candidates)
                 for side, inputs in enumerate(sides))


def _run(plans, views, changed, halo, *, loss, shared_base, report):
    began = perf_counter() if report is not None else None
    if report is not None:
        report.update(view_s=0.0, join_s=0.0, result_s=0.0, row_reads=0)
    anchors = {p: rows.keys() for p, rows in changed.rows.items()}
    deps = set().union(*(plan.predicates for plan in plans if plan.predicates & anchors.keys()))
    if not deps:
        if report is not None:
            report["view_s"] = perf_counter() - began
        return ops._empty
    if not shared_base:
        views = tuple(ops._project(view, deps) for view in views)
    window, periods = ops._affected_window(changed, views, halo)
    read = ops._extend(window, halo)
    before, after = _worlds(views, read, deps, loss=loss, shared_base=shared_base, report=report)
    if report is not None:
        report["view_s"] = perf_counter() - began
        split = report["view_s"]
        began = perf_counter()
    offered = _join(plans, before, after, window, loss=loss, anchors=anchors)
    if report is not None:
        report["join_s"] = max(0.0, perf_counter() - began - (report["view_s"] - split))
        began = perf_counter()
    result = trim_empty_tiles(PeriodicWorld(offered, periods))
    if report is not None:
        report["result_s"] = perf_counter() - began
    return result


def _advance(plans, physical, done, combined, delta, halo, loss, *, report=None):
    return _run(plans, (physical, done, combined), delta, halo, loss=loss, shared_base=True, report=report)


def _transition(plans, before, after, halo, *, loss, changed, report=None):
    return _run(plans, (before, after), changed, halo, loss=loss, shared_base=False, report=report)


def _certificate_step(plans, stable_before, seed, old, protect, added, window, halo, loss):
    """Replay the exact certificate operator using keys changed by its local edit."""
    anchors = {predicate: rows.keys() for predicate, rows in added.items() if rows}
    active = [plan for plan in plans if plan.predicates & anchors.keys()]
    candidates = seed.read(window)
    if active:
        deps = set().union(*(plan.predicates for plan in active))
        views = stable_before, ops._empty, PeriodicWorld(added)
        before, after = _worlds(views, ops._extend(window, halo), deps,
                                loss=loss, shared_base=True, report=None)
        proposed = _join(active, before, after, window, loss=loss, anchors=anchors)
        candidates = ops.merge_rows(backend, candidates, proposed)
    if not candidates:
        return {}
    present = old.read(window, keys=candidates)
    if not loss:
        return ops.difference_rows(candidates, present)
    eligible = ops.intersect_rows(backend, candidates, present)
    return ops.difference_rows(eligible, protect.read(window, keys=eligible)) if eligible else {}

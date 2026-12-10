"""Stratified DRedc-MTL with reusable exact counters and lazy propagation."""

from contextvars import ContextVar
from dataclasses import fields
from decimal import Decimal
from functools import partial
from time import perf_counter

from . import backend, evaluation, operations as ops
from .persistent_counts import CountDomain, CountTable, graph_events
from .count_book import CountBook, Geometry, PositiveRows, positive_filter, settle
from .periodic_world import PeriodicWorld, trim_empty_tiles


_metrics = ContextVar("scc_persistent_metrics", default=None)
_snapshot = ContextVar("scc_persistent_snapshot", default=None)
_empty = ops._empty


def _difference(before, after):
    if isinstance(after, PositiveRows):
        return positive_filter(before, after, keep=False)
    return ops._difference(before, after)


_closure = partial(ops._closure, advance=evaluation._advance, difference=_difference,
                   certificate_step=evaluation._certificate_step)


class CountSnapshot:
    """Bind reusable counters to starting data and a model treated as read-only."""

    def __init__(self, explicit, world, program, layers, books):
        self.explicit, self.model, self.periods = explicit, world.rows, world.periods
        self.program = tuple(map(str, program))
        self.layers = layers
        self.books = books
        self._by_stratum = True
        self.index = {predicate: index for index, (predicates, _) in enumerate(layers)
                      for predicate in predicates}

    def count_row(self, kind, predicate, entity):
        if predicate in self.index:
            return self.books[self.index[predicate]].row(kind, predicate, entity)
        geometry = Geometry.covering((PeriodicWorld(self.explicit),))
        events = graph_events()
        if kind == "Cnr":
            row = self.explicit.get(predicate, {}).get(entity, ())
            spans = backend.coalescing(list(row)) if len(row) > 1 else row
            CountTable(()).add(events, kind, predicate, entity, spans, 1)
        return CountBook(events, geometry).row(kind, predicate, entity)

    @property
    def events(self):
        events = {kind: {predicate: rows for book in self.books for predicate, rows in book.events[kind].items()}
                  for kind in ("Cnr", "Cr")}
        events["Cnr"].update((predicate, rows) for predicate, rows in self.explicit.items()
                             if predicate not in self.index)
        return events

    def value(self, kind, predicate, entity, time):
        time = Decimal(time)
        if not time.is_finite():
            raise ValueError("support counts are defined at finite time points")
        if predicate not in self.index:
            point = backend.Interval(time, time, False, False)
            return int(kind == "Cnr" and any(
                backend.Interval.inclusion(point, span)
                for span in self.explicit.get(predicate, {}).get(entity, ())))
        return self.count_row(kind, predicate, entity).value(time)


def from_archive(explicit, cr, periods, events, domain):
    """Attach counters already verified against this archive's original inputs."""
    expected = CountDomain.for_program(cr.Program, *periods)
    missing = object()
    if any(getattr(domain, field.name, missing) != getattr(expected, field.name)
           for field in fields(CountDomain)):
        raise ValueError("the archived count geometry does not match the starting model")
    world = PeriodicWorld(cr.D, periods)
    geometry = Geometry.archived(expected, world)
    layers = ops._stratum_plans(cr.Program)
    books = [CountBook({kind: ops._select(relations, predicates) for kind, relations in events.items()}, geometry)
             for predicates, _ in layers]
    return CountSnapshot(explicit, world, cr.Program, layers, books)


def bootstrap(explicit, cr, periods):
    """Build exact initial counters over an existing closure without rematerializing."""
    layers = ops._stratum_plans(cr.Program)
    world, e_old = PeriodicWorld(cr.D, periods), PeriodicWorld(explicit)
    halo = CountDomain.for_program(cr.Program, *periods).halo
    books = []
    for predicates, plans in layers:
        deps = set().union(*(plan.predicates for plan in plans))
        inputs = ops._project(e_old, predicates), ops._project(world, deps)
        table, _ = ops._counter(plans, *inputs, halo)
        books.append(CountBook(table.events, Geometry.covering(inputs, halo)))
    return CountSnapshot(explicit, world, cr.Program, layers, books)


def last_run_metrics():
    return _metrics.get()


def updated_counts():
    return _snapshot.get()


def _group_legacy_snapshot(snapshot, world, program):
    """Repartition a pre-stratum snapshot without re-evaluating its support."""
    layers = ops._stratum_plans(program)
    books = []
    for predicates, _ in layers:
        previous = sorted({snapshot.index[predicate] for predicate in predicates})
        books.append(CountBook.combine([snapshot.books[index] for index in previous]))
    return CountSnapshot(snapshot.explicit, world, program, layers, books)


def _remember_changes(target, delta):
    for predicate in delta.rows:
        target[predicate] = trim_empty_tiles(ops._project(delta, {predicate}))


def DRED(explicit, cr, e_minus, e_plus, varrho_left, left_period, left_len,
         varrho_right, right_period, right_len, do_count=False, is_acyclic=False, *, snapshot=None):
    """Close each stratum in order, carrying exact counts to the next batch."""
    del left_period, left_len, right_period, right_len, do_count, is_acyclic
    _snapshot.set(None)
    periods = varrho_left, varrho_right
    if any(rule.negative_body for rule in cr.Program):
        raise ValueError("stratum maintenance currently requires a positive program")
    halo = CountDomain.for_program(cr.Program, *periods).halo
    stats = dict(reused_snapshot=snapshot is not None, bootstrap_s=0.0, maintenance_s=0.0,
                 support_delta_s=0.0, commit_s=0.0, lookup_s=0.0,
                 rebased_rows=0, touched_rows=0, grounding_changes=0)
    report = {"path": "stratum_persistent", "counts": "cross_batch_exact", "components": [],
              "persistent_counts": stats}
    _metrics.set({"scc": report})
    if snapshot is None:
        began = perf_counter()
        snapshot = bootstrap(explicit, cr, periods)
        stats["bootstrap_s"] = perf_counter() - began
    elif (snapshot.model is not cr.D or snapshot.periods != periods
          or snapshot.program != tuple(map(str, cr.Program))
          or (snapshot.explicit is not explicit and snapshot.explicit != explicit)):
        raise ValueError("the count snapshot belongs to a different starting materialization")

    old = PeriodicWorld(cr.D, periods)
    if not getattr(snapshot, "_by_stratum", False):
        snapshot = _group_legacy_snapshot(snapshot, old, cr.Program)
    e_old = PeriodicWorld(explicit)
    # Overlapping explicit records carry one support at each time point.
    inserted = PeriodicWorld(ops.merge_rows(backend, e_plus) if e_plus else e_plus)
    e_add = _difference(inserted, e_old)
    e_del = _difference(ops._intersection(PeriodicWorld(e_minus), e_old), inserted)
    e_kept = _difference(e_old, e_del)
    e_new = ops._views((e_kept, e_add))
    layers, books = snapshot.layers, snapshot.books.copy()
    report["planned_strata"] = len(layers)
    remaining = old.rows.keys() - snapshot.index.keys()
    final = {predicate: ops._project(old, {predicate}) for predicate in remaining}
    net_deleted, net_added = {}, {}
    outside = (e_del.rows.keys() | e_add.rows.keys()) - snapshot.index.keys()
    _remember_changes(net_deleted, ops._project(e_del, outside))
    _remember_changes(net_added, ops._project(e_add, outside))
    for predicate in outside:
        final[predicate] = ops._project(e_new, {predicate})

    for stratum, (predicates, plans) in enumerate(layers, start=1):
        deps = set().union(*(plan.predicates for plan in plans)) - predicates
        original = ops._project(old, predicates)
        removed, added = ops._project(e_del, predicates), ops._project(e_add, predicates)
        if not (deps & (net_deleted.keys() | net_added.keys()) or removed.rows or added.rows):
            for predicate in predicates:
                final[predicate] = ops._project(original, {predicate})
            continue
        began = perf_counter()
        phase = {"stratum": stratum, "predicates": sorted(predicates),
                 "delete": ops._phase_report(), "insert": ops._phase_report()}
        report["components"].append(phase)
        lower_old = ops._project(old, deps)
        lower_new = ops._views(final[predicate] for predicate in deps if predicate in final)
        lower_deleted = ops._views(net_deleted[predicate] for predicate in deps & net_deleted.keys())
        lower_added = ops._views(net_added[predicate] for predicate in deps & net_added.keys())
        lower_kept = _difference(lower_old, lower_deleted)
        recursive = tuple(plan for plan in plans if plan.predicates & predicates)
        nonrecursive = tuple(plan for plan in plans if not plan.predicates & predicates)
        nr_plans = tuple((plan, "Cnr") for plan in nonrecursive)
        r_plans = tuple((plan, "Cr") for plan in recursive)
        before_delete = ops._views((lower_old, original))
        frozen = ops._views((lower_kept, original))

        # Debit lower strata's lost supports before filtering this stratum's D.
        book = settle(books[stratum - 1], nr_plans, lower_old, lower_kept, (lower_deleted,),
                      removed, _empty, halo, stats)
        protect = book.positive("Cnr")
        initial_losses = (evaluation._transition(plans, before_delete, frozen, halo, loss=True, changed=lower_deleted)
                          if lower_deleted.rows else _empty)
        candidates = ops._intersection(ops._views((removed, initial_losses)), original)
        lookup = perf_counter()
        start_delete = _difference(candidates, protect)
        stats["lookup_s"] += perf_counter() - lookup
        overdeleted = _closure(cr, start_delete, frozen, recursive, halo, loss=True,
                              old=original, protect=protect, report=phase["delete"])
        survivors = _difference(original, overdeleted)
        survivor_world = ops._views((lower_kept, survivors))

        # The final D can include a certified tail. Account for the entire
        # change before reading Cr, so its old cyclic supports cannot seed recovery.
        book = settle(book, r_plans, before_delete, survivor_world, (lower_deleted, overdeleted),
                      _empty, _empty, halo, stats)
        lookup = perf_counter()
        recover = positive_filter(overdeleted, book.positive("Cr"), keep=True)
        stats["lookup_s"] += perf_counter() - lookup
        phase["overdeleted_segments"] = ops._size(overdeleted)
        phase["recursive_seed_segments"] = ops._size(recover)

        grown_base = ops._views((lower_new, survivors))
        lower_growth = (evaluation._transition(plans, survivor_world, grown_base, halo, loss=False, changed=lower_added)
                        if lower_added.rows else _empty)
        start_growth = _difference(ops._views((recover, added, lower_growth)), survivors)
        grown = _closure(cr, start_growth, grown_base, recursive, halo, loss=False,
                        old=survivors, protect=_empty, report=phase["insert"])
        result = ops._views((survivors, grown))
        books[stratum - 1] = settle(book, nr_plans + r_plans, survivor_world, ops._views((lower_new, result)),
                                    (lower_added, grown), _empty, added, halo, stats)
        for predicate in predicates:
            final[predicate] = ops._project(result, {predicate})
        # D is contained in the old truth, and A is disjoint from the survivors.
        # Old-vs-new truth changes are exactly the two differences between D and A.
        _remember_changes(net_deleted, _difference(overdeleted, grown))
        _remember_changes(net_added, _difference(grown, overdeleted))
        phase["seconds"] = perf_counter() - began

    world = ops._views(final.values())
    cr.D = world.rows
    left, right = world.periods
    left_map, right_map = backend.build_period(cr.D, left, right)
    _snapshot.set(CountSnapshot(e_new.rows, world, cr.Program, layers, books))
    return (e_new.rows, cr, left, right, left_map, right_map,
            left.right_value - left.left_value if left else None,
            right.right_value - right.left_value if right else None)

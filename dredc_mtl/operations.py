"""Dependency strata, interval views and certified propagation."""

from collections import defaultdict
from copy import copy
from decimal import Decimal
from fractions import Fraction
from math import ceil, floor
from time import perf_counter

import networkx as nx

from . import backend
from .period_certificate import StationaryTail, certify_periodic_closure
from .periodic_world import (
    PeriodicWorld, combine_views, difference_rows, domain, intersect_rows, merge_rows, trim_empty_tiles,
)
from .persistent_counts import CountTable, body_atoms
from .rule_plan import RulePlan


_empty = PeriodicWorld({})


def _component_plans(program):
    graph = nx.DiGraph()
    for rule in program:
        head = rule.head.get_predicate()
        graph.add_node(head)
        graph.add_edges_from((source, head) for source in body_atoms(rule))
    components = nx.condensation(graph)
    rules = defaultdict(list)
    for number, rule in enumerate(program):
        component = components.graph["mapping"][rule.head.get_predicate()]
        rules[component].append(RulePlan(rule, number))
    return components, rules


def _stratum_plans(program):
    """Combine SCCs of equal dependency depth into one ordered stratum."""
    components, rules = _component_plans(program)
    return [
        (set().union(*(components.nodes[node]["members"] for node in generation)),
         tuple(plan for node in generation for plan in rules[node]))
        for generation in nx.topological_generations(components)
    ]


def _select(rows, predicates):
    return {p: rows[p] for p in predicates if p in rows and rows[p]}


def _project(world, predicates):
    return PeriodicWorld(_select(world.rows, predicates), world.periods)


def _extend(window, halo):
    return backend.Interval(window.left_value - halo, window.right_value + halo, False, False)


def _clip(row, window):
    return backend.Interval.list_intersection(list(row), [window]) if row else []


def _put(target, predicate, key, row):
    if row:
        target.setdefault(predicate, {}).setdefault(key, []).extend(row)


def _coalesce(output):
    for rows in output.values():
        for key, row in rows.items():
            if len(row) > 1:
                rows[key] = backend.coalescing(row)
    return output


def _views(parts, halo=0):
    parts = tuple(part for part in parts if part.rows)
    if not parts:
        return _empty
    if len(parts) == 1:
        return parts[0]
    if all(part.periods == parts[0].periods for part in parts):
        rows = {predicate: entries for part in parts for predicate, entries in part.rows.items()}
        if len(rows) != sum(len(part.rows) for part in parts):
            rows = merge_rows(backend, *(part.rows for part in parts))
        return PeriodicWorld(rows, parts[0].periods)
    window, periods = domain(backend, parts, halo)
    return PeriodicWorld(merge_rows(backend, *(part.read(window) for part in parts)), periods)


def _difference(before, after):
    if not after.rows or not before.rows:
        return before
    if not any(before.periods) and not any(before._extent[2:]):
        right = after.rows
        if any(after.periods):
            a, b = before.bounds
            right = after.read(backend.Interval(a, b, False, False), keys=before.rows)
        return PeriodicWorld(difference_rows(before.rows, right))
    return trim_empty_tiles(combine_views(backend, before, after, "difference"))


def _intersection(left, right):
    if not left.rows or not right.rows:
        return _empty
    if not any(left.periods) and not any(left._extent[2:]):
        a, b = left.bounds
        right_rows = right.read(backend.Interval(a, b, False, False), keys=left.rows)
        return PeriodicWorld(intersect_rows(backend, left.rows, right_rows))
    if not any(right.periods) and not any(right._extent[2:]):
        return _intersection(right, left)
    return trim_empty_tiles(combine_views(backend, left, right, "intersection"))


def _counter(plans, explicit, inputs, halo):
    window, periods = domain(backend, (explicit, inputs), halo)
    table = CountTable(tuple(plan.rule for plan in plans), window)
    table.build(explicit.read(window), inputs.read(_extend(window, halo)))
    return table, periods


def _affected_window(changed, fixed, halo):
    if not any(changed.periods) and not any(changed._extent[2:]):
        a, b = changed.bounds
        return backend.Interval(a - halo, b + halo, False, False), (None, None)
    return domain(backend, (*fixed, changed), halo)


def _proposal(cr, accumulated, delta, tails, validate):
    # Search only directions with fresh facts. Static periods may be different
    # from the original materialization's periods once a stratum has been finalized.
    stable = []
    for direction, mark in zip((-1, 1), tails, strict=True):
        edge, length = mark.boundary + direction * (cr.w + cr.w / 2), mark.period
        a, b = (edge - length, edge) if direction < 0 else (edge, edge + length)
        stable.append(backend.Interval(a, b, direction > 0, direction < 0))
    left, right = backend.find_period_candidates(cr, *stable, accumulated.rows, delta.rows)
    if not any((left, right)):
        return None
    aligned = []
    for direction, period, previous, mark in zip((-1, 1), (left, right), accumulated.periods, tails, strict=True):
        if period is None:
            aligned.append(previous)
            continue
        length = period.right_value - period.left_value
        edge = period.left_value if direction < 0 else period.right_value
        margin = mark.boundary + direction * cr.w / 2
        steps = Fraction(margin - edge) / Fraction(length)
        offset = (min(0, floor(steps)) if direction < 0 else max(0, ceil(steps))) * length
        aligned.append(backend.Interval(period.left_value + offset, period.right_value + offset,
                                       period.left_open, period.right_open))
    before, after = accumulated.bounds
    for period in aligned:
        if period is not None:
            before = min(before, period.left_value)
            after = max(after, period.right_value)
    witness = accumulated.read(backend.Interval(before, after, False, False))
    candidate = PeriodicWorld(witness, tuple(aligned))
    return candidate if validate(candidate) else None


def _closure(cr, seed, stable_before, plans, halo, *, loss, old, protect, report,
             advance, difference, certificate_step):
    """Close one stratum phase, certifying PDS candidates on the actual frontier."""
    if not seed.rows or not plans:
        return seed
    fixed = (seed, stable_before, old, protect)
    axis, bases = domain(backend, fixed, halo)
    tails = tuple(StationaryTail(edge, period.right_value - period.left_value if period else Decimal(1))
                  for edge, period in zip((axis.left_value, axis.right_value), bases, strict=True))
    detector = copy(cr)
    detector.w = halo * 2
    detector.base_interval = backend.Interval(axis.left_value, axis.right_value, False, False)
    detector.min_x, detector.max_x = axis.left_value, axis.right_value
    # The current stratum can use endpoints introduced by lower phases. Include
    # these in the ruler origin while retaining the original time grid.
    detector.points = sorted(set(detector.points) | {axis.left_value, axis.right_value})

    def full_step(added, window):
        return certificate_step(plans, stable_before, seed, old, protect, added, window, halo, loss)

    done, delta = _empty, seed
    for number in range(1, 4097):
        report["waves"] = number
        if not delta.rows:
            return done
        if number > 1 and halo and not any(delta._extent[2:]):
            def validate(proposal):
                began = perf_counter()
                valid = certify_periodic_closure(backend, done, proposal, proposal.periods,
                                                 tails, halo, full_step)
                report["certificate_s"] += perf_counter() - began
                report["proposals"] += 1
                return valid

            candidate = _proposal(detector, done, delta, tails, validate)
            if candidate is not None:
                report["periods"] = [str(p) if p is not None else None for p in candidate.periods]
                return candidate
        combined = _views((done, delta))
        offered = advance(plans, stable_before, done, combined, delta, halo, loss)
        if loss:
            offered = difference(_intersection(offered, old), protect)
        else:
            offered = difference(offered, old)
        done, delta = combined, difference(offered, combined)
    raise RuntimeError("Stratum phase did not obtain a finite closure or a periodic certificate after 4096 waves")


def _size(view):
    return sum(map(len, (row for rows in view.rows.values() for row in rows.values())))


def _phase_report():
    return {"waves": 0, "proposals": 0, "certificate_s": 0.0, "periods": [None, None]}

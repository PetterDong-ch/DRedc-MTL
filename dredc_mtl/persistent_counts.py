"""Support-counter construction and signed endpoint events."""

from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache

import networkx as nx
from meteor_reasoner.classes.interval import Interval

from .groundings import GroundingCollector


def body_atoms(rule):
    """List positive atomic predicates read by an ordinary or binary literal."""
    return tuple(part.get_predicate() for literal in rule.body
                 for part in (getattr(literal, 'left_literal', literal),
                              getattr(literal, 'right_literal', None))
                 if part is not None)


def classification(program):
    """A support is recursive when a positive premise stays in its head SCC."""
    graph = nx.DiGraph()
    bodies = [frozenset(body_atoms(rule)) for rule in program]
    for rule, body in zip(program, bodies, strict=True):
        head = rule.head.get_predicate()
        graph.add_node(head)
        graph.add_edges_from((predicate, head) for predicate in body)
    components = {predicate: block for block in nx.strongly_connected_components(graph) for predicate in block}
    return [(body, 'Cr' if body & components[rule.head.get_predicate()] else 'Cnr')
            for rule, body in zip(program, bodies, strict=True)]


@lru_cache(maxsize=8192)
def location(time, after_point):
    return time, after_point


def add_change(row, key, amount):
    value = row.get(key, 0) + amount
    if value:
        row[key] = value
    else:
        row.pop(key, None)


def graph_events():
    return {'Cnr': {}, 'Cr': {}}


@dataclass(frozen=True)
class CountDomain:
    """Represent the whole time line by a finite core and one tile per periodic side."""

    lower: Decimal | None
    upper: Decimal | None
    left_length: Decimal | None
    right_length: Decimal | None
    halo: Decimal

    @classmethod
    def for_program(cls, program, left, right):
        """Derive a conservative metric horizon from every body and head operator."""
        def radius(literal):
            if hasattr(literal, 'left_literal'):
                interval = literal.operator.interval
                if interval.left_value == 0 and not interval.left_open:
                    raise ValueError('closed-zero Since/Until requires a different locality proof')
                return width(interval) + max(radius(literal.left_literal), radius(literal.right_literal))
            return sum((width(op.interval) for op in getattr(literal, 'operators', ())), Decimal(0))

        def width(interval):
            bound = max(abs(Decimal(interval.left_value)), abs(Decimal(interval.right_value)))
            if not bound.is_finite():
                raise ValueError('global periodic counting requires bounded operators')
            return bound

        halo = max((radius(rule.head) + max(map(radius, rule.body), default=Decimal(0))
                    for rule in program), default=Decimal(0))
        left_length = left.right_value - left.left_value if left is not None else None
        right_length = right.right_value - right.left_value if right is not None else None
        if any(length is not None and (not length.is_finite() or length <= 0)
               for length in (left_length, right_length)):
            raise ValueError('period must be finite and positive')
        # 在源事实进入稳定周期后再留足规则的读取范围和一个额外周期。
        lower = left.left_value - halo - 2 * left_length if left_length is not None else None
        upper = right.right_value + halo + 2 * right_length if right_length is not None else None
        return cls(lower, upper, left_length, right_length, halo)

    def window(self, interval):
        return interval(self.lower if self.lower is not None else Decimal('-Infinity'),
                        self.upper if self.upper is not None else Decimal('Infinity'),
                        self.lower is None, self.upper is None)


class CountTable:
    """Build the two support counters over an existing fixed materialization."""

    def __init__(self, program, window=None):
        self.program = tuple(program)
        if any(rule.negative_body for rule in self.program):
            raise ValueError("support counting requires positive DatalogMTL rules")
        self.window = window
        self.rule_types = classification(self.program)
        self.events = graph_events()

    def add(self, events, kind, predicate, entity, intervals, sign):
        for span in intervals:
            if self.window is not None:
                span = Interval.intersection(span, self.window)
                if span is None:
                    continue
            row = events[kind].setdefault(predicate, {}).setdefault(entity, {})
            add_change(row, location(span.left_value, span.left_open), sign)
            add_change(row, location(span.right_value, not span.right_open), -sign)

    def build(self, explicit, materialized):
        events = graph_events()
        for predicate, rows in explicit.items():
            for entity, spans in rows.items():
                self.add(events, "Cnr", predicate, entity, spans, 1)

        collector = GroundingCollector(materialized)
        for number, (rule, (_, kind)) in enumerate(zip(self.program, self.rule_types, strict=True)):
            for proof in collector.collect(rule, number):
                self.add(events, kind, proof.head_predicate, proof.head_entity, proof.intervals, 1)
        self.events = events

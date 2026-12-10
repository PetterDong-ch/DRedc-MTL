"""Collect the supports of fully grounded rules in a fixed materialization."""

from dataclasses import dataclass
from typing import NamedTuple

from meteor_reasoner.classes.interval import Interval
from meteor_reasoner.classes.literal import BinaryLiteral
from meteor_reasoner.classes.term import Term
from meteor_reasoner.materialization.coalesce import coalescing
from meteor_reasoner.materialization.index_build import build_index
from meteor_reasoner.materialization.naive_join import naive_join


Entity = tuple[Term, ...]
AtomKey = tuple[str, Entity]
Binding = tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class Grounding:
    """One rule substitution and its union of head-time witnesses."""

    rule_number: int
    binding: Binding
    head_predicate: str
    head_entity: Entity
    body_keys: tuple[AtomKey, ...]
    intervals: tuple[Interval, ...]

    @property
    def key(self):
        return self.rule_number, self.binding

    @property
    def head_key(self):
        return self.head_predicate, self.head_entity


class BodyOccurrence(NamedTuple):
    position: int
    argument: int
    predicate: str
    terms: Entity


def body_occurrences(rule):
    """Match each relational atom to the pinned join's grounded argument slots."""
    if rule.negative_body:
        raise ValueError("persistent groundings require positive DatalogMTL rules")
    for position, literal in enumerate(rule.body):
        children = (literal.left_literal, literal.right_literal) if isinstance(literal, BinaryLiteral) else (literal,)
        atoms = (atom for atom in children if atom.get_predicate() not in {"Top", "Bottom"})
        for argument, atom in enumerate(atoms):
            yield BodyOccurrence(position, argument, atom.get_predicate(), atom.get_entity())


class GroundingCollector:
    """Reuse the fact index while building the initial counters."""

    def __init__(self, world):
        self.world = world
        self.index = build_index(world)

    def collect(self, rule, rule_number):
        occurrences = tuple(body_occurrences(rule))
        groups = {}

        def observe(context, grounded, predicate, entity, spans):
            binding = tuple(sorted(context.items()))
            keys = tuple(dict.fromkeys(
                (atom.predicate, grounded[atom.position][atom.argument])
                for atom in occurrences
            ))
            previous = groups.get(binding)
            if previous is None:
                groups[binding] = predicate, entity, keys, list(spans)
                return
            if previous[:3] != (predicate, entity, keys):
                raise ValueError(f"grounding {rule_number}, {binding!r} has conflicting atoms")
            if previous[3] != spans:
                previous[3].extend(spans)

        naive_join(rule, self.world, None, self.index, observe=observe)
        for binding, (predicate, entity, keys, spans) in groups.items():
            yield Grounding(rule_number, binding, predicate, entity, keys, tuple(coalescing(spans)))

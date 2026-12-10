"""Plan positive rule groundings once across fixed before and after interpretations."""

from collections import defaultdict
from copy import copy
from functools import lru_cache
from typing import NamedTuple

from meteor_reasoner.classes.literal import BinaryLiteral, Literal
from meteor_reasoner.classes.term import Term
from meteor_reasoner.materialization.apply import apply, reverse_apply
from meteor_reasoner.materialization.coalesce import coalescing
from meteor_reasoner.materialization.join_util import interval_merge

from .groundings import AtomKey, Binding, BodyOccurrence, Grounding
from .support_deltas import delta_record


_SPECIAL = {'Top', 'Bottom'}


class GroundBinding(NamedTuple):
    """A complete substitution, its occurrence keys, and the worlds containing them."""

    binding: Binding
    keys: tuple[AtomKey, ...]
    membership_mask: int


class GroundingPair(NamedTuple):
    before: Grounding | None
    after: Grounding | None


def _fixed(terms, context):
    return [(position, term.name if term.type == 'constant' else context[term.name])
            for position, term in enumerate(terms) if term.type == 'constant' or term.name in context]


def _unify(terms, entity, context):
    if len(terms) != len(entity):
        return None
    assigned = context.copy()
    for term, value in zip(terms, entity, strict=True):
        if term.type == 'constant':
            if term != value:
                return None
        elif assigned.setdefault(term.name, value.name) != value.name:
            return None
    return assigned


class _RowDomain:
    """Index the union of ground keys, leaving interval reads in their own worlds."""

    def __init__(self, relations):
        self.relations = relations
        self.size = max(map(len, relations), default=0)
        self.columns = {}

    def keys(self):
        previous = []
        for rows in self.relations:
            if not any(rows is earlier for earlier in previous):
                for entity in rows:
                    if not any(entity in earlier for earlier in previous):
                        yield entity
                previous.append(rows)

    def mask(self, entity):
        return sum(1 << position for position, rows in enumerate(self.relations) if entity in rows)

    def column(self, position):
        if position not in self.columns:
            result = defaultdict(list)
            for entity in self.keys():
                if position < len(entity):
                    result[entity[position].name].append(entity)
            self.columns[position] = result
        return self.columns[position]

    def candidates(self, terms, context):
        fixed = _fixed(terms, context)
        if not fixed:
            return self.keys()
        if len(fixed) == len(terms):
            return (tuple(_constant(value) for _, value in fixed),)
        indexed = [(position, value) for position, value in fixed if position in self.columns]
        selected = indexed or fixed[:1]
        return min((self.column(position).get(value, ()) for position, value in selected), key=len)


@lru_cache(maxsize=8192)
def _constant(name):
    return Term.new_term(name)


class PairedWorld:
    """Share lazy predicate indexes across rules without sharing temporal row contents."""

    def __init__(self, before, after, *additional):
        self.before = before
        self.after = after
        self.worlds = (before, after, *additional)
        self.membership_mask = (1 << len(self.worlds)) - 1
        self._domains = {}

    def relation(self, predicate):
        if predicate not in self._domains:
            self._domains[predicate] = _RowDomain(tuple(world.get(predicate, {}) for world in self.worlds))
        return self._domains[predicate]


def _copy_literal(literal):
    """Isolate the argument slots and operator lists that the shared evaluator mutates."""
    grounded = copy(literal)
    if isinstance(literal, BinaryLiteral):
        grounded.left_literal = _copy_literal(literal.left_literal)
        grounded.right_literal = _copy_literal(literal.right_literal)
    elif isinstance(literal, Literal):
        grounded.atom = copy(literal.atom)
        grounded.operators = list(literal.operators)
    return grounded


class _SupportReader:
    """Memoize bounded literal results for one fixed world and one rule."""

    def __init__(self, plan, world, reuse):
        self.plan = plan
        self.world = world

        @lru_cache(maxsize=2048)
        def evaluate(position, entities):
            slots = plan.body_slots[position]
            if reuse is not None and slots:
                predicates = (plan.occurrences[slot].predicate for slot in slots)
                if all(reuse.world.get(predicate, {}).get(entity, ()) == world.get(predicate, {}).get(entity, ())
                       for predicate, entity in zip(predicates, entities, strict=True)):
                    return reuse.evaluate(position, entities)
            return plan._literal_support(world, position, entities)

        self.evaluate = evaluate

    def __call__(self, binding, keys):
        return self.plan._support(self.evaluate, self.plan.ground_head(binding), keys)


class RulePlan:
    """Use occurrence anchors for sparse changes and one filtered scan for dense changes."""

    def __init__(self, rule, rule_number=0):
        if rule.negative_body or not rule.body or isinstance(rule.head, BinaryLiteral):
            raise ValueError('the paired planner requires a positive rule with a nonempty body and an atomic head')
        self.rule = rule
        self.rule_number = rule_number
        self.head_predicate = rule.head.get_predicate()
        self.head_terms = rule.head.get_entity()
        self.occurrences, self.body_slots = self._compile_body(rule.body)
        self.predicates = frozenset(atom.predicate for atom in self.occurrences)
        self._variables = tuple(frozenset(term.name for term in atom.terms if term.type == 'variable')
                                for atom in self.occurrences)
        bound = frozenset().union(*self._variables)
        if not self.head_terms or any(term.type == 'variable' and term.name not in bound for term in self.head_terms):
            raise ValueError('the paired planner requires a range-restricted head')
        self._head_temporal = bool(getattr(rule.head, 'operators', ()))

    @staticmethod
    def _compile_body(body):
        occurrences = []
        slots = []
        prefix_variables = set()
        for position, literal in enumerate(body):
            binary = isinstance(literal, BinaryLiteral)
            atoms = ((literal.left_literal, literal.right_literal) if binary else (literal,))
            if binary:
                # With two special names the pinned DFS probes its right operand.
                atoms = tuple(atom for atom in atoms if atom.get_predicate() not in _SPECIAL) or atoms[1:]
            indices = []
            for argument, atom in enumerate(atoms):
                terms = atom.get_entity()
                if not terms:
                    raise ValueError('the pinned MeTeoR atom must have a nonempty entity tuple')
                use_shared_index = not binary or len(atoms) == 1
                known = sum(term.type == 'constant' or term.name in prefix_variables for term in terms)
                if use_shared_index and 2 < known < len(terms):
                    raise ValueError('the pinned MeTeoR index does not cover this partially bound atom')
                indices.append(len(occurrences))
                occurrences.append(BodyOccurrence(position, argument, atom.get_predicate(), terms))
                prefix_variables.update(term.name for term in terms if term.type == 'variable')
            slots.append(tuple(indices))
        return tuple(occurrences), tuple(slots)

    def ground_head(self, binding):
        context = dict(binding)
        return tuple(_constant(context[term.name]) if term.type == 'variable' else term for term in self.head_terms)

    def _order(self, domains, remaining, bound):
        bound = set(bound)
        remaining = list(remaining)
        order = []

        def priority(position):
            terms = self.occurrences[position].terms
            fixed = sum(term.type == 'constant' or term.name in bound for term in terms)
            return fixed != len(terms), not fixed, domains[position].size, -fixed, position

        while remaining:
            selected = min(remaining, key=priority)
            order.append(selected)
            remaining.remove(selected)
            bound.update(self._variables[selected])
        return tuple(order)

    def bindings(self, worlds, anchors=None):
        """Yield each affected full binding once, with exact side membership.

        Anchors map predicates to changed ground entities. The keys in each result
        follow ``occurrences``, independently of the planner's traversal order.
        The old/new membership bits are 1 and 2, and additional worlds start at 4.
        """
        domains = tuple(worlds.relation(atom.predicate) for atom in self.occurrences)
        positions = tuple(range(len(self.occurrences)))
        if any(not domain.size for domain in domains):
            return
        selected = {} if anchors is None else {predicate: rows for predicate, rows in anchors.items()
                                               if rows and predicate in self.predicates}
        if anchors is not None and not selected:
            return
        match_keys = tuple(selected.get(atom.predicate, ()) for atom in self.occurrences)
        keys = [None] * len(positions)

        def walk(order, depth, context, mask, owner, anchored):
            if depth == len(order):
                if anchored:
                    yield GroundBinding(tuple(sorted(context.items())), tuple(keys), mask)
                return
            position = order[depth]
            atom, domain = self.occurrences[position], domains[position]
            matching = match_keys[position]
            for entity in domain.candidates(atom.terms, context):
                changed = entity in matching
                if owner is not None and position < owner and changed:
                    continue
                next_mask = mask & domain.mask(entity)
                if not next_mask:
                    continue
                assigned = _unify(atom.terms, entity, context)
                if assigned is not None:
                    keys[position] = atom.predicate, entity
                    yield from walk(order, depth + 1, assigned, next_mask, owner, anchored or changed)

        original = self._order(domains, positions, ())
        starts = sum(map(len, match_keys))
        dense = len(positions) > 1 and starts * 2 >= domains[original[0]].size
        if anchors is None or dense:
            yield from walk(original, 0, {}, worlds.membership_mask, None, anchors is None)
            return

        for position in positions:
            if not match_keys[position]:
                continue
            atom, domain = self.occurrences[position], domains[position]
            remaining = (other for other in positions if other != position)
            order = self._order(domains, remaining, self._variables[position])
            for entity in match_keys[position]:
                mask = domain.mask(entity)
                if mask:
                    context = _unify(atom.terms, entity, {})
                    if context is not None:
                        keys[position] = atom.predicate, entity
                        yield from walk(order, 0, context, mask, position, True)

    def _literal_support(self, world, position, entities):
        literal = self.rule.body[position]
        if not isinstance(literal, BinaryLiteral) and not getattr(literal, 'operators', ()):
            predicate = literal.get_predicate()
            entity = literal.get_entity() if predicate in _SPECIAL else entities[0]
            return world.get(predicate, {}).get(entity, ())
        grounded = _copy_literal(literal)
        if isinstance(grounded, BinaryLiteral):
            # The pinned join passes only the grounded, nonspecial operand slots.
            grounded.set_entity(entities)
        elif grounded.get_predicate() not in _SPECIAL:
            grounded.set_entity(entities[0])
        return apply(grounded, world)

    def _support(self, evaluate, head_entity, keys):
        body = []
        for position, slots in enumerate(self.body_slots):
            values = evaluate(position, tuple(keys[slot][1] for slot in slots))
            if not values:
                return ()
            body.append(values)
        # With a plain head, a single conjunct contributes its witness union directly.
        if len(body) == 1 and not self._head_temporal:
            return tuple(coalescing(body[0]))
        result = interval_merge(body)
        if result and self._head_temporal:
            head = _copy_literal(self.rule.head)
            head.set_entity(head_entity)
            result = reverse_apply(head, {self.head_predicate: {head_entity: result}})
        return tuple(coalescing(result))

    def support(self, world, binding, keys):
        """Evaluate an already complete binding in one fixed world using MeTeoR operators."""
        def evaluate(position, entities):
            return self._literal_support(world, position, entities)

        return self._support(evaluate, self.ground_head(binding), keys)

    def support_reader(self, world, *, reuse=None):
        """Return a wave-local callable ``(binding, keys) -> support``.

        A reader for the same rule on another fixed world can supply literally
        unchanged rows. Neither interpretation is retained by the rule plan.
        """
        if reuse is not None and reuse.plan is not self:
            raise ValueError('support reader reuse requires the same rule plan')
        return _SupportReader(self, world, reuse)

    def pairs(self, worlds, anchors=None):
        """Keep independent time witnesses while sharing relational enumeration."""
        old = self.support_reader(worlds.before)
        new = self.support_reader(worlds.after, reuse=old)
        for binding, keys, mask in self.bindings(worlds, anchors):
            head = self.ground_head(binding)
            left = self._support(old.evaluate, head, keys) if mask & 1 else ()
            right = self._support(new.evaluate, head, keys) if mask & 2 else ()
            if left or right:
                body_keys = tuple(dict.fromkeys(keys))
                metadata = self.rule_number, binding, self.head_predicate, head, body_keys
                yield GroundingPair(Grounding(*metadata, left) if left else None,
                                    Grounding(*metadata, right) if right else None)

    def deltas(self, worlds, anchors=None):
        """Yield signed proof coverage differences in the existing SupportDelta format."""
        for before, after in self.pairs(worlds, anchors):
            proof = before or after
            change = delta_record(self.rule_number, proof.binding, *proof.head_key, proof.body_keys,
                                  before.intervals if before else (), after.intervals if after else ())
            if change is not None:
                yield change

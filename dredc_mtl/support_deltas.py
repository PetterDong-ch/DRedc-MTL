"""Interval differences for one complete grounded rule."""

from dataclasses import dataclass

from meteor_reasoner.classes.interval import Interval


@dataclass(frozen=True, slots=True)
class SupportDelta:
    """Changes to the union of witnesses of one complete grounded rule."""

    rule_number: int
    binding: tuple
    head_predicate: str
    head_entity: tuple
    body_keys: tuple
    lost: tuple
    gained: tuple


def difference(left, right):
    """Subtract two coalesced witness unions while preserving the old rows."""
    if len(left) * len(right) < 16:
        return tuple(Interval.diff_list_incre(left, right))
    return tuple(Interval.diff_list_incre_opt(list(left), right))


def delta_record(rule_number, binding, head_predicate, head_entity, body_keys, old, new):
    if old == new:
        return None
    lost, gained = difference(old, new), difference(new, old)
    if lost or gained:
        return SupportDelta(rule_number, binding, head_predicate, head_entity, body_keys, lost, gained)
    return None

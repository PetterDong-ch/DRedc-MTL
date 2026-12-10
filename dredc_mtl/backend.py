"""MeTeoR primitives and period detection for an incremental propagation round."""

from collections import defaultdict
from decimal import Decimal
from itertools import chain

from meteor_reasoner.canonical.canonical_representation import CanonicalRepresentation
from meteor_reasoner.canonical.utils import find_left_period_incre, find_periods, find_right_period_incre
from meteor_reasoner.classes.atom import Atom
from meteor_reasoner.classes.interval import Interval
from meteor_reasoner.materialization.coalesce import coalescing
from meteor_reasoner.utils.loader import load_dataset, load_program
from meteor_reasoner.utils.operate_dataset import dataset_is_empty, dataset_union

__all__ = [
    "CanonicalRepresentation", "Interval", "build_period", "coalescing",
    "dataset_is_empty", "dataset_union", "find_period_candidates", "find_periods",
    "load_dataset", "load_program",
]

_NEGATIVE_INFINITY = Decimal("-Infinity")
_POSITIVE_INFINITY = Decimal("Infinity")


def find_period_candidates(detector, left_hint, right_hint, accumulated_rows, frontier_rows):
    """Return the candidate tiles on every side reached by the current frontier.

    Look for repeated ruler windows in the unchanged region containing the
    detector's anchor. A direction with no frontier cannot contribute a tile.
    If the frontier reaches both directions, require both candidates together.
    """
    anchor = detector.base_interval
    left_limit = _NEGATIVE_INFINITY
    right_limit = _POSITIVE_INFINITY
    spans = chain.from_iterable(row for relation in frontier_rows.values() for row in relation.values())
    for span in spans:
        if Interval.intersection(anchor, span) is not None:
            return None, None
        if span.right_value <= anchor.left_value:
            left_limit = max(left_limit, span.right_value)
        elif span.left_value >= anchor.right_value:
            right_limit = min(right_limit, span.left_value)
        else:
            raise ValueError("frontier interval has no defined side of the period anchor")

    if left_limit == _NEGATIVE_INFINITY and right_limit == _POSITIVE_INFINITY:
        return None, None
    width = detector.w
    left_inner = detector.min_x if left_hint is None else left_hint.right_value + width
    right_inner = detector.max_x if right_hint is None else right_hint.left_value - width
    if left_inner - left_limit <= width or right_limit - right_inner <= width:
        return None, None

    left_candidate = right_candidate = None
    if left_limit != _NEGATIVE_INFINITY:
        window = Interval(left_limit, left_inner, True, False)
        left_candidate, _ = find_left_period_incre(accumulated_rows, window, detector, left_hint)
        if left_candidate is None:
            return None, None
    if right_limit != _POSITIVE_INFINITY:
        window = Interval(right_inner, right_limit, False, True)
        right_candidate, _ = find_right_period_incre(accumulated_rows, window, detector, right_hint)
        if right_candidate is None:
            return None, None
    return left_candidate, right_candidate


def build_period(rows, left, right):
    """Project the stored interval rows onto the two representative tiles."""
    left_pattern, right_pattern = defaultdict(list), defaultdict(list)
    outputs = tuple((tile, mapping) for tile, mapping in ((left, left_pattern), (right, right_pattern))
                    if tile is not None)
    if outputs:
        for predicate, relation in rows.items():
            for entity, spans in relation.items():
                atom = str(Atom(predicate, entity))
                for tile, pattern in outputs:
                    pattern[atom].extend(Interval.list_intersection(spans, [tile]))
    return left_pattern, right_pattern

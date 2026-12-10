"""Run DRedc-MTL updates from MeTeoR text inputs."""

import argparse
import json
import sys
from contextlib import redirect_stdout
from copy import deepcopy
from decimal import Decimal, InvalidOperation
from pathlib import Path


def _input_lines(path):
    for line_number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        text = line.strip()
        if text and not text.startswith("#"):
            yield line_number, text


def _read_rules(path, load_program):
    lines = list(_input_lines(path))
    aliases = (("[-]", "Boxminus"), ("[+]", "Boxplus"),
               ("<->", "Diamondminus"), ("<+>", "Diamondplus"))
    rules = []
    for _, line in lines:
        for character, operator in aliases:
            line = line.replace(character, operator)
        rules.append(line.removesuffix("."))
    try:
        return load_program(rules)
    except Exception as error:
        # The upstream rule parser may raise Exception for invalid syntax.
        for (number, _), rule in zip(lines, rules, strict=True):
            try:
                load_program([rule])
            except Exception as invalid_rule:
                raise ValueError(f"{path}:{number}: {invalid_rule}") from invalid_rule
        raise ValueError(f"{path}: {error}") from error


def _read_facts(path, load_dataset):
    if path is None:
        return {}
    lines = list(_input_lines(path))
    dataset = load_dataset([line for _, line in lines])
    count = sum(len(spans) for rows in dataset.values() for spans in rows.values())
    if count != len(lines):
        # The upstream fact loader ignores malformed lines, including update lines.
        for number, line in lines:
            if not load_dataset([line]):
                raise ValueError(f"{path}:{number}: expected a fact such as P(a)@[1,2)")
        raise ValueError(f"{path}: the number of parsed facts differs from the input")
    return dataset


def _fact_strings(dataset):
    for predicate, rows in sorted(dataset.items()):
        for entity, intervals in sorted(rows.items(), key=lambda row: tuple(map(str, row[0]))):
            arguments = tuple(map(str, entity))
            atom = predicate if arguments == ("nan",) else f"{predicate}({','.join(arguments)})"
            for interval in intervals:
                yield f"{atom}@{interval}"


def _parse_count_query(query, load_dataset):
    atom, separator, timestamp = query.rpartition("@")
    if not separator or not atom or "@" in atom:
        raise ValueError(f"invalid --count query {query!r}: expected an atom and time, such as P(a)@1.5")
    try:
        time = Decimal(timestamp)
    except InvalidOperation as error:
        raise ValueError(f"invalid --count query {query!r}: the time must be a finite decimal") from error
    if not time.is_finite():
        raise ValueError(f"invalid --count query {query!r}: the time must be finite")
    dataset = load_dataset([f"{atom}@0"])
    if len(dataset) != 1:
        raise ValueError(f"invalid --count atom {atom!r}")
    predicate, rows = next(iter(dataset.items()))
    if len(rows) != 1:
        raise ValueError(f"invalid --count atom {atom!r}")
    return predicate, next(iter(rows)), time


def _run(arguments):
    from . import CountDomain
    from .backend import CanonicalRepresentation, find_periods, load_dataset, load_program
    from .engine import DRED, bootstrap, updated_counts

    queries = [_parse_count_query(query, load_dataset) for query in arguments.count]
    program = _read_rules(arguments.rules, load_program)
    if any(rule.negative_body for rule in program):
        raise ValueError("DRedc-MTL requires positive DatalogMTL rules")
    CountDomain.for_program(program, None, None)
    explicit = _read_facts(arguments.facts, load_dataset)
    if not any(
        interval.left_value.is_finite() or interval.right_value.is_finite()
        for rows in explicit.values()
        for intervals in rows.values()
        for interval in intervals
    ):
        raise ValueError(f"{arguments.facts}: MeTeoR initialization needs an initial fact with a finite endpoint")
    model = CanonicalRepresentation(deepcopy(explicit), deepcopy(program))
    model.initilization()
    model.D, _, left, left_rows, left_length, right, right_rows, right_length = find_periods(model)

    batches = []
    if arguments.delete is not None or arguments.insert is not None:
        batches.append((arguments.delete, arguments.insert))
    batches.extend(tuple(None if name == "-" else Path(name) for name in pair) for pair in arguments.batch)
    counters = None
    for delete_file, insert_file in batches:
        removed = _read_facts(delete_file, load_dataset)
        added = _read_facts(insert_file, load_dataset)
        explicit, model, left, right, left_rows, right_rows, left_length, right_length = DRED(
            explicit, model, removed, added, left, left_rows, left_length,
            right, right_rows, right_length, snapshot=counters,
        )
        counters = updated_counts()
    if counters is None and queries:
        counters = bootstrap(explicit, model, (left, right))

    result = {
        "explicit_facts": list(_fact_strings(explicit)),
        "representative_materialization": list(_fact_strings(model.D)),
        "periods": {
            "left": str(left) if left is not None else None,
            "right": str(right) if right is not None else None,
        },
    }
    if queries:
        result["counts"] = [
            {
                "query": query,
                "Cnr": counters.value("Cnr", predicate, entity, time),
                "Cr": counters.value("Cr", predicate, entity, time),
            }
            for query, (predicate, entity, time) in zip(arguments.count, queries, strict=True)
        ]
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m dredc_mtl",
        description="Materialize initial facts, apply update batches, and write JSON to standard output.",
        epilog=("The materialization contains a finite representative. When a left or right period is "
                "present, its facts repeat with the indicated interval length toward that end."),
    )
    parser.add_argument("--rules", required=True, type=Path, metavar="FILE",
                        help="UTF-8 rules, one per line, such as P(X):-B(X)")
    parser.add_argument("--facts", required=True, type=Path, metavar="FILE",
                        help="UTF-8 initial facts, one per line, such as B(a)@[1,2)")
    parser.add_argument("--delete", type=Path, metavar="FILE", help="facts to remove in this batch")
    parser.add_argument("--insert", type=Path, metavar="FILE", help="facts to add in this batch")
    parser.add_argument("--batch", action="append", nargs=2, default=[], metavar=("DELETE", "INSERT"),
                        help="apply another batch, using - for an empty side (repeatable)")
    parser.add_argument("--count", action="append", default=[], metavar="ATOM@TIME",
                        help="query exact final Cnr and Cr, such as 'P(a)@1.5' (repeatable)")
    arguments = parser.parse_args(argv)
    try:
        with redirect_stdout(sys.stderr):
            result = _run(arguments)
    except (OSError, ValueError, ArithmeticError, RuntimeError) as error:
        parser.exit(2, f"{parser.prog}: error: {error}\n")
    json.dump(result, sys.stdout, ensure_ascii=False, indent=2)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

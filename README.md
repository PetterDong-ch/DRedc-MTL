# DRedc-MTL

DRedc-MTL incrementally maintains the materialization of positive DatalogMTL programs with bounded temporal operators. It processes each stratum through overdeletion, rederivation, and insertion, then passes net fact changes to later strata. The engine maintains exact support counts over both finite intervals and periodic tails.

## Run an example

Clone the repository and install its dependency in a Python virtual environment.

```sh
git clone https://github.com/PetterDong-ch/DRedc-MTL.git
cd DRedc-MTL
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
```

Create a rule that derives `P(a)` at time `t` whenever `B(a)` holds somewhere in `[t,t+2]`. Start with `B(a)` on `[0,5]`, then delete it at time `2`.

```sh
cat > rules.txt <<'EOF'
P(X):-Diamondplus[0,2]B(X)
EOF

cat > facts.txt <<'EOF'
B(a)@[0,5]
EOF

cat > delete.txt <<'EOF'
B(a)@2
EOF

python -m dredc_mtl --rules rules.txt --facts facts.txt \
  --delete delete.txt --count 'B(a)@2' --count 'P(a)@2'
```

The output reports `B(a)@[0,2)` and `B(a)@(2,5]` as explicit facts. It still contains `P(a)@[-2,5]` because the rule has a surviving witness in every required window. At time `2`, `B(a)` has `Cnr = 0` and `P(a)` has `Cnr = 1`. Both have `Cr = 0`.

## Inputs and outputs

Use one rule or fact per line in UTF-8. Facts accept a single time such as `B(a)@2` or an interval such as `B(a)@[0,5]`. At least one initial fact must have a finite endpoint. For `Since` and `Until`, use an open endpoint when the lower bound is zero.

| Option | What it does |
| --- | --- |
| `--rules FILE`, `--facts FILE` | Load the program and initial explicit facts, then build the initial materialization. |
| `--delete FILE`, `--insert FILE` | Apply one batch with either or both update files. |
| `--batch DELETE INSERT` | Apply another batch in command-line order, reusing the counters. Use `-` for an empty side. Repeat as needed. |
| `--count 'ATOM@TIME'` | Query the final `Cnr` and `Cr` for an atom at a specific time. Repeat for multiple queries. |

The command writes JSON with the final explicit facts, a finite representative of the materialization, and left and right period intervals where present. Each tail repeats in its direction by the length of its period interval. Use `python -m dredc_mtl --help` to see all options.

## How counting works

At a given head time, each rule with a fixed binding of its object variables contributes one support if it derives the head. Multiple time witnesses for that binding are merged into a single head coverage. `Cnr` counts explicit support and support from rules whose bodies read only outside the head’s stratum. `Cr` counts support from rules that read within the head’s stratum.

- The [update engine](dredc_mtl/engine.py) maintains facts and counters by stratum and reuses the resulting counters in the next batch.
- [`settle()` and `CountBook.patch()`](dredc_mtl/count_book.py) compute changes in grounded head coverage, record signed endpoint events, and update the affected count rows. For periodic rows, the patch aligns the old counts and the change on a common period for each affected tail.
- The [period search (PDS)](dredc_mtl/backend.py) proposes repeating fact blocks. The [period certificate](dredc_mtl/period_certificate.py) checks when those blocks can be reused in the update.

The included MeTeoR runtime modules retain their MIT license. [Source and license details](meteor_reasoner/UPSTREAM.md)

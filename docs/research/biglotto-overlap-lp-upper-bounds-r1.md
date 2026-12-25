# Big Lotto ceilings for 11-20 tickets: overlap linear program (R1)

Upper bounds on the best `OFFICIAL_ANY_PRIZE` probability any `K`-ticket
portfolio can have, `K = 11..20`. Pure combinatorics: no draw history, no
change to any registered strategy's tickets. The optima stay open.

- Method and certificate builder: `src/lottolab/research/biglotto_overlap_lp_upper_bounds_r1.py`
- Certificate: `docs/research/matrix-native-results/biglotto-overlap-lp-upper-bounds-r1.json`
- Independent recheck: `tools/msa_verify_biglotto_overlap_bounds.py`
- Previous bounds: `src/lottolab/research/b649_chained_upper_bounds_r1.py`

## Results

"Best known" is the catalog's current best layout. The gap is ceiling minus
best known, in percentage points.

| K | best known | new ceiling | old ceiling | gap old → new |
|---|---|---|---|---|
| 11 | 27329833/85900584 | 9116463/28633528 (31.8384%) | 839067/2603048 (32.2340%) | 0.418 → 0.023 |
| 12 | 29455477/85900584 | 29468125/85900584 (34.3049%) | 35220589/100217348 (35.1442%) | 0.854 → 0.015 |
| 13 | 716941/1952286 | 31571461/85900584 (36.7535%) | 114417239/300652044 (38.0564%) | 1.333 → 0.030 |
| 14 | 8408849/21475146 | 11219799/28633528 (39.1841%) | 35193295/85900584 (40.9698%) | 1.814 → 0.028 |
| 15 | 2976525/7158382 | 35731933/85900584 (41.5968%) | 5997083/13666002 (43.8832%) | 2.302 → 0.016 |
| 16 | 1348445/3067878 | 1643003/3734808 (43.9916%) | 281390239/601304088 (46.7967%) | 2.843 → 0.038 |
| 17 | 6597775/14316764 | 4958600/10737573 (46.1799%) | 149454413/300652044 (49.7101%) | 3.626 → 0.096 |
| 18 | 41316509/85900584 | 225362/466851 (48.2728%) | 316427413/601304088 (52.6235%) | 4.525 → 0.175 |
| 19 | 6148553/12271512 | 5408299/10737573 (50.3680%) | 41743250/75163011 (55.5370%) | 5.433 → 0.264 |
| 20 | 1864666/3579191 | 45026683/85900584 (52.4172%) | 15281069/26143656 (58.4504%) | 6.353 → 0.320 |

Ticket counts 1-10 (proven optima) and 21-34 (chained bounds) are unchanged.

K16-K20 are tightened further by R3 (`biglotto-overlap-lp-upper-bounds-r3.md`).

## Setting

A ticket `A` is a 6-subset of 49 numbers. An outcome is a main draw plus a
special; it matters only through the 7-set `D` they form, and `A` wins when
`|A ∩ D| >= 3`. Each `D` stands for 7 outcomes. Let `N = C(49,7)`, `W(A)` the
7-sets `A` wins, `S = |W(A)| = 2,658,776`, `U` the size of the union over a
portfolio, `pair(t) = |W(A) ∩ W(B)|` for `|A ∩ B| = t` (increasing in `t`),
and `B(K)` any upper bound on `U` over all `K`-ticket portfolios.

## Which portfolios need to be bounded (Lemma R)

Take a `K`-ticket portfolio that is lexicographically maximal in (`U`, count of
numbers used, count of distinct tickets). For `K >= 11`:

1. **It uses all 49 numbers.** `6K > 49`, so if a number is unused another is
   on two tickets. The exchange lemma of `b649_k1_k8_global_optimality`
   replaces one copy by the unused number without lowering `U`.
2. **Its tickets are distinct.** A duplicate can be replaced by a ticket not yet
   held: `U` cannot drop and the twin keeps the numbers used.
3. **Every ticket carries its weight.** Replace ticket `i` by a uniformly random
   ticket. Every 7-set is won by the same fraction `S/N` of all tickets, so the
   new ticket adds `S (N - U_{-i}) / N` sets on average, which cannot exceed
   what ticket `i` added. Since `U_{-i} <= B(K-1)`, ticket `i` wins at least
   `g = S (N - B(K-1)) / N` sets no other ticket wins.

So two of its tickets share at most `S - g` winning sets: `pair(t) <= S - g`.
This caps the overlap at 3 numbers for `K = 11, 12` and 4 for `K = 13..20`.
`B(10)` is the proven optimum; `B(K-1)` for `K > 11` is the previous row.

## Variables

| symbol | meaning |
|---|---|
| `n_d` | numbers that are on exactly `d >= 1` tickets |
| `y` | ticket triples of each type: three pairwise overlaps and the common overlap `a` |
| `P_t` | ticket pairs with overlap `t` |
| `c_j` | 7-sets won by exactly `j >= 1` tickets |

The program maximises `U = Σ c_j`.

## Identities

- `Σ n_d = 49`, `Σ d n_d = 6K`
- `Σ y = C(K,3)`, and every pair lies in `K-2` triples:
  `Σ_types (pairs of overlap t in the type) y = (K-2) P_t`
- `Σ t P_t = Σ C(d,2) n_d`, `Σ a y = Σ C(d,3) n_d`
- `Σ j c_j = K S`
- `Σ C(j,2) c_j = Σ pair(t) P_t`
- `Σ C(j,3) c_j = Σ (sets all three win) y`

## Lemmas on number degrees

Let `D_1 >= D_2 >= ... >= D_6` be the six largest number degrees and suppose
`low_i <= D_i <= high_i` (a *box*).

- **Box.** At least `i` numbers have degree `>= low_i`; at most `i-1` have
  degree `> high_i`.
- **Excess.** For `r = 1..6` let `H` be `r` numbers of largest degree. A triple
  with common overlap `a` has at least `a - r` common numbers outside `H`, so
  `Σ_triples (a-r)+ <= Σ_{x∉H} C(d_x,3) <= Σ C(d,3) n_d - Σ_{i<=r} C(low_i,3)`.
  The same holds for pairs with `C(d,2)`.
- **Third tickets, common part.** For a pair `A, B` with overlap `t`,
  `Σ_C |A∩B∩C| = Σ_{x∈A∩B} (d_x - 2) <= Σ_{i<=t} (high_i - 2)`.
- **Third tickets, both tickets.**
  `Σ_C (|A∩C| + |B∩C|) = Σ_{x∈A} (d_x-1) + Σ_{x∈B} (d_x-1) - 2t <= 2 (Σ_{i<=6} (high_i - 1) - t)`.
- **The same two sums with a threshold.** For any `tau`,
  `d - 1 <= tau + (d-1-tau)+`, so for one pair the second sum exceeds
  `2 (6 tau - t)` by at most its own tickets' excess. Every ticket is in `K-1`
  pairs, so over any choice of pairs these excesses add up to at most
  `(K-1) Σ d (d-1-tau)+ n_d`. Likewise the first sum exceeds `t tau` by at most
  `Σ_{x∈A∩B} (d_x-2-tau)+`, adding up to at most `Σ C(d,2) (d-2-tau)+ n_d`.
  The program carries one non-negative excess variable per `(tau, t)`.

## Bound and certificate

The maximal portfolio's degree vector lies in one of the boxes, and there its
counts satisfy every row, so `U <= max over boxes of the program's value`.
Boxes are split (branch and bound) until the worst one is a single vector.
Degrees beyond the sixth add nothing.

For multipliers `y` (non-negative on inequalities, free on identities) weak
duality gives

`max <= y·rhs + Σ_x upper_x · max(0, objective_x - (Aᵀy)_x)`,

with the variable bounds `n_d <= 49`, `y <= C(K,3)`, `P_t <= C(K,2)`,
`c_j <= K S / j`. The formula holds for **any** such `y`, so the stored integer
multipliers give a rigorous bound in exact arithmetic whatever solver produced
them. The bound is `7 · floor(value)` outcomes.

## Checks

```bash
PYTHONPATH=src python -m lottolab.research.biglotto_overlap_lp_upper_bounds_r1 --check
```

```bash
python tools/msa_verify_biglotto_overlap_bounds.py
```

The second program imports nothing from `lottolab`: it counts winning sets with
a number-by-number dynamic program, builds the program column by column and
checks that every degree vector lies in a box.

Small lotteries (pool 7-12, 51 cases) were solved by exhaustive search and compared with
the same method; no true optimum exceeds its bound. The unit tests repeat a
subset of these instances and evaluate every row on real and random
portfolios.

Rebuilding the multipliers needs the `research` extra (OR-Tools):

```bash
PYTHONPATH=src python -m lottolab.research.biglotto_overlap_lp_upper_bounds_r1 --write
```

## Limits

- The remaining gaps do not show that better layouts exist; they may be slack in
  the program.
- 21 tickets and more still use the chained bounds, so the reported ceiling
  jumps from 52.42% at 20 tickets to 61.36% at 21.

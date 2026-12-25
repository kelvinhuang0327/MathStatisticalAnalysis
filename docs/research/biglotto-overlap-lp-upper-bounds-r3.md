# Big Lotto 16-20 tickets: tighter ceilings (R3) and the K16-K20 search (BGX1)

Pure combinatorics: no draw history, no database. The event is
`OFFICIAL_ANY_PRIZE` (any official prize, 普獎 included).

- Bound module and certificate builder: `src/lottolab/research/biglotto_overlap_lp_upper_bounds_r3.py`
- Certificate: `docs/research/matrix-native-results/biglotto-overlap-lp-upper-bounds-r3.json`
- Independent recheck: `tools/msa_verify_biglotto_overlap_bounds.py docs/research/matrix-native-results/biglotto-overlap-lp-upper-bounds-r3.json`
- Search engine (shared with K21-K54): `src/lottolab/research/biglotto_k21_k54_anneal_r3.{c,py}`

## What changed in the bound

R1 (BGC1, `biglotto-overlap-lp-upper-bounds-r1.md`) optimised over number
degrees, pair overlaps and ticket-triple types. For 16-19 tickets its optimum
put every high-degree number on a handful of tickets while keeping all pair
overlaps at most 1, which no portfolio can do. R3 keeps every R1 row and adds
the per-ticket overlap sum `o_A = sum_{B != A} |A & B| = sum_{x in A} (d_x - 1)`
with counts `q_o` (tickets with `o_A = o`):

- `sum q_o = K`, `sum o q_o = sum d (d-1) n_d`
- `2 sum_types (t1 t2 + t1 t3 + t2 t3) y = sum o^2 q_o - 2 sum t^2 P_t`
- for `s >= 0`: `sum (6s - o)+ q_o <= sum d (s+1-d)+ n_d` and
  `sum (o - 6s)+ q_o <= sum d (d-1-s)+ n_d`
- `o_A` lies between `6 - min(6, floor((49 top - 6K)/(top - 1)))` and the sum of
  `high_i - 1` over the box's six largest degrees.

Proofs are in the module docstring. The certificate format, branch and bound
and weak-duality check are R1's; the R3 rows are evaluated column by column in
the independent verifier as well.

## Results

Percentages are P(at least one of K tickets wins any prize). Gap = ceiling minus
best known, in percentage points.

| K | best known (unchanged) | old ceiling (R1) | new ceiling (R3) | gap old → new |
|---|---|---|---|---|
| 16 | 43.9537% | 43.9916% | 43.9871% | 0.038 → 0.034 |
| 17 | 46.0843% | 46.1799% | 46.1394% | 0.096 → 0.055 |
| 18 | 48.0981% | 48.2728% | 48.1885% | 0.175 → 0.090 |
| 19 | 50.1043% | 50.3680% | 50.2366% | 0.264 → 0.132 |
| 20 | 52.0974% | 52.4172% | 52.3529% | 0.320 → 0.256 |

## Search

The shared engine now accepts 16-54 tickets and an optional degree-preserving
exchange move (`--exchange PERMILLE`; without it K21-K54 runs are unchanged).
Starts per K: the current layout, the best K+1 layout minus its least useful
ticket, and two random near-regular layouts with pairwise overlap at most 1.
A layout is replaced only if its full C(49,7) count, in C and in Python, is
strictly lower. Per-K results and CPU seconds are in the PR.

## Checks

```bash
PYTHONPATH=src python -m lottolab.research.biglotto_overlap_lp_upper_bounds_r3 --check
python tools/msa_verify_biglotto_overlap_bounds.py docs/research/matrix-native-results/biglotto-overlap-lp-upper-bounds-r3.json
```

Rebuilding the multipliers needs OR-Tools (the `research` extra) and takes
about half a minute:

```bash
PYTHONPATH=src python -m lottolab.research.biglotto_overlap_lp_upper_bounds_r3 --write
```

## Limits

- The remaining gaps do not show that better layouts exist; the worst boxes
  for 17-20 tickets still let a few tickets hold every high-degree number.

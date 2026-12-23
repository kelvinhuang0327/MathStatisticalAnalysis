/*
 * Enumeration and exact counting helper of p638_k9_degree_two_enumeration_r1.py.
 *
 * A structure is the multiset of ticket sets of the numbers that are on two or
 * more of the nine tickets; a private number fills each ticket to six. A draw is
 * a six-set of 38 numbers, and N(A) counts the draws that give every ticket at
 * most two hits and no hit to the tickets of A.
 *
 *   graphs V E CAP SHARD SHARDS MODE
 *       Orderly generation of the loopless multigraphs on V vertices with E
 *       edges and degree at most CAP, one per isomorphism class. MODE: "count"
 *       (V = 9: exact losses of every non-equivalent zone pair), "list" (print
 *       the graphs only).
 *   completions
 *       Reads the shared sets of size three or more and their automorphisms,
 *       generates every way to add the shared pairs (one per class), and counts.
 *   fast
 *       Reads structures whose numbers are on at most two tickets (36 pair
 *       multiplicities each) and prints N(A) by inclusion-exclusion.
 *   generic
 *       Reads structures of any shape (count, then ticket masks) and prints N(A)
 *       by walking the shared numbers of the draw.
 *
 * Pair positions are ordered by columns: (0,1), (0,2), (1,2), (0,3), ...
 */

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

enum { TICKETS = 9, PICK = 6, NUMBERS = 38, PAIRS = 36, SETS = TICKETS + PAIRS };
enum { UNIVERSES = 8, SHARD_DEPTH = 5, KEEP = 64, SAMPLE_EVERY = 250000 };

static int64_t choose[64][8];
static int pair_of[TICKETS][TICKETS];
static int pair_first[PAIRS], pair_second[PAIRS];
static int set_mask[SETS];

static void die(const char *message) {
    fprintf(stderr, "%s\n", message);
    exit(2);
}

static void init_common(void) {
    for (int n = 0; n < 64; n++) {
        choose[n][0] = 1;
        for (int k = 1; k < 8; k++) choose[n][k] = n ? choose[n - 1][k - 1] + choose[n - 1][k] : 0;
    }
    int position = 0;
    for (int j = 1; j < TICKETS; j++)
        for (int i = 0; i < j; i++) {
            pair_of[i][j] = pair_of[j][i] = position;
            pair_first[position] = i;
            pair_second[position] = j;
            position++;
        }
    for (int t = 0; t < TICKETS; t++) set_mask[t] = 1 << t;
    for (int p = 0; p < PAIRS; p++)
        set_mask[TICKETS + p] = (1 << pair_first[p]) | (1 << pair_second[p]);
}

/* ---- inclusion-exclusion counting (every number on at most two tickets) ---- */

/* Universe index 0: one avoided ticket (32 numbers); 1 + o: two avoided tickets
 * sharing o numbers (26 + o numbers). r: numbers a ticket shares with A. */
static int64_t one_table[UNIVERSES][7];
static int64_t two_table[UNIVERSES][7][7][7];
static int64_t three_table[UNIVERSES][7][7][7][7][7][7];

static int universe_size(int u) { return u == 0 ? NUMBERS - PICK : 26 + u - 1; }

static int64_t three_hits_one(int universe, int size) {
    int64_t total = 0;
    for (int h = 3; h <= size; h++) total += choose[size][h] * choose[universe - size][PICK - h];
    return total;
}

static int64_t three_hits_two(int universe, int a, int b, int c) {
    int64_t total = 0;
    int rest = universe - a - b + c;
    for (int x = 0; x <= c; x++)
        for (int y = 0; y <= a - c && x + y <= PICK; y++)
            for (int z = 0; z <= b - c && x + y + z <= PICK; z++) {
                int w = PICK - x - y - z;
                if (w > rest || x + y < 3 || x + z < 3) continue;
                total += choose[c][x] * choose[a - c][y] * choose[b - c][z] * choose[rest][w];
            }
    return total;
}

static int64_t three_hits_three(int universe, int a, int b, int c, int ab, int ac, int bc) {
    int pa = a - ab - ac, pb = b - ab - bc, pc = c - ac - bc;
    int rest = universe - (a + b + c - ab - ac - bc);
    int64_t total = 0;
    for (int x = 0; x <= ab; x++)
        for (int y = 0; y <= ac && x + y <= PICK; y++)
            for (int z = 0; z <= bc && x + y + z <= PICK; z++)
                for (int i = 0; i <= pa && x + y + z + i <= PICK; i++) {
                    if (x + y + i < 3) continue;
                    for (int j = 0; j <= pb && x + y + z + i + j <= PICK; j++) {
                        if (x + z + j < 3) continue;
                        for (int k = 0; k <= pc && x + y + z + i + j + k <= PICK; k++) {
                            int w = PICK - x - y - z - i - j - k;
                            if (y + z + k < 3 || w > rest) continue;
                            total += choose[ab][x] * choose[ac][y] * choose[bc][z] * choose[pa][i] *
                                     choose[pb][j] * choose[pc][k] * choose[rest][w];
                        }
                    }
                }
    return total;
}

static void init_fast(void) {
    for (int u = 0; u < UNIVERSES; u++) {
        int n = universe_size(u);
        for (int r1 = 0; r1 <= PICK; r1++) {
            int a = PICK - r1;
            one_table[u][r1] = three_hits_one(n, a);
            for (int r2 = 0; r2 <= PICK; r2++) {
                int b = PICK - r2;
                for (int ab = 0; ab <= PICK; ab++) {
                    if (ab <= a && ab <= b) two_table[u][r1][r2][ab] = three_hits_two(n, a, b, ab);
                    for (int r3 = 0; r3 <= PICK; r3++) {
                        int c = PICK - r3;
                        for (int ac = 0; ac <= PICK; ac++)
                            for (int bc = 0; bc <= PICK; bc++) {
                                if (ab + ac > a || ab + bc > b || ac + bc > c) continue;
                                three_table[u][r1][r2][r3][ab][ac][bc] =
                                    three_hits_three(n, a, b, c, ab, ac, bc);
                            }
                    }
                }
            }
        }
    }
}

/* Four tickets with three hits each use twelve incidences, so all six drawn
 * numbers are shared inside the four: opposite pairs are drawn equally often. */
static int64_t three_hits_four(int m[TICKETS][TICKETS], const int *t) {
    int64_t total = 0;
    for (int p = 0; p <= 3; p++)
        for (int q = 0; p + q <= 3; q++) {
            int r = 3 - p - q;
            total += choose[m[t[0]][t[1]]][p] * choose[m[t[2]][t[3]]][p] *
                     choose[m[t[0]][t[2]]][q] * choose[m[t[1]][t[3]]][q] *
                     choose[m[t[0]][t[3]]][r] * choose[m[t[1]][t[2]]][r];
        }
    return total;
}

typedef struct {
    int64_t all;
    int64_t with[TICKETS];
    int64_t with_two[PAIRS];
} Fours;

static void count_fours(int m[TICKETS][TICKETS], Fours *f) {
    memset(f, 0, sizeof *f);
    int t[4];
    for (t[0] = 0; t[0] < TICKETS; t[0]++)
        for (t[1] = t[0] + 1; t[1] < TICKETS; t[1]++)
            for (t[2] = t[1] + 1; t[2] < TICKETS; t[2]++)
                for (t[3] = t[2] + 1; t[3] < TICKETS; t[3]++) {
                    int64_t value = three_hits_four(m, t);
                    if (!value) continue;
                    f->all += value;
                    for (int i = 0; i < 4; i++) {
                        f->with[t[i]] += value;
                        for (int j = i + 1; j < 4; j++) f->with_two[pair_of[t[i]][t[j]]] += value;
                    }
                }
}

/* N(A) for A = {a} (b < 0) or {a, b}; a number is on at most two tickets. */
static int64_t fast_avoid(int m[TICKETS][TICKETS], const Fours *fours, int a, int b) {
    int u = b < 0 ? 0 : 1 + m[a][b];
    int ids[TICKETS], r[TICKETS], n = 0;
    for (int t = 0; t < TICKETS; t++) {
        if (t == a || t == b) continue;
        ids[n] = t;
        r[n] = m[t][a] + (b < 0 ? 0 : m[t][b]);
        n++;
    }
    int64_t total = choose[universe_size(u)][PICK];
    total += fours->all - fours->with[a];
    if (b >= 0) total += fours->with_two[pair_of[a][b]] - fours->with[b];
    for (int i = 0; i < n; i++) {
        total -= one_table[u][r[i]];
        for (int j = i + 1; j < n; j++) {
            int ij = m[ids[i]][ids[j]];
            total += two_table[u][r[i]][r[j]][ij];
            for (int k = j + 1; k < n; k++) {
                int ik = m[ids[i]][ids[k]], jk = m[ids[j]][ids[k]];
                if (ij + ik + jk >= 3) total -= three_table[u][r[i]][r[j]][r[k]][ij][ik][jk];
            }
        }
    }
    return total;
}

/* ---- generic counting by walking the shared numbers of the draw ---- */

typedef struct {
    int types;
    int mask[64];
    int copies[64];
    int private_count[TICKETS];
    int unused; /* numbers on no ticket */
    int64_t avoid[SETS];
} Walk;

static void walk_leaf(Walk *w, const int *hits, int hit_mask, int drawn, int64_t ways) {
    int need = PICK - drawn;
    int64_t product[PICK + 1] = {1};
    for (int t = 0; t < TICKETS; t++) {
        int p = w->private_count[t];
        int top = 2 - hits[t] < p ? 2 - hits[t] : p;
        if (top <= 0) continue;
        int64_t c1 = p, c2 = top > 1 ? choose[p][2] : 0;
        for (int d = need; d > 0; d--)
            product[d] += c1 * product[d - 1] + (d > 1 ? c2 * product[d - 2] : 0);
    }
    for (int d = need; d > 0 && w->unused; d--)
        for (int k = 1; k <= d; k++) product[d] += choose[w->unused][k] * product[d - k];
    /* Removing an untouched ticket divides by 1 + p x + C(p, 2) x^2. */
    int64_t without[TICKETS][PICK + 1];
    for (int t = 0; t < TICKETS; t++) {
        if (hit_mask >> t & 1) continue;
        int p = w->private_count[t];
        int64_t c1 = p, c2 = p >= 2 ? choose[p][2] : 0;
        for (int d = 0; d <= need; d++)
            without[t][d] = product[d] - (d > 0 ? c1 * without[t][d - 1] : 0) -
                            (d > 1 ? c2 * without[t][d - 2] : 0);
        w->avoid[t] += ways * without[t][need];
    }
    for (int s = TICKETS; s < SETS; s++) {
        if (hit_mask & set_mask[s]) continue;
        int a = pair_first[s - TICKETS], b = pair_second[s - TICKETS];
        int p = w->private_count[b];
        int64_t c1 = p, c2 = p >= 2 ? choose[p][2] : 0;
        int64_t series[PICK + 1];
        for (int d = 0; d <= need; d++)
            series[d] = without[a][d] - (d > 0 ? c1 * series[d - 1] : 0) -
                        (d > 1 ? c2 * series[d - 2] : 0);
        w->avoid[s] += ways * series[need];
    }
}

static void walk(Walk *w, int index, int *hits, int hit_mask, int drawn, int64_t ways) {
    if (index == w->types) {
        walk_leaf(w, hits, hit_mask, drawn, ways);
        return;
    }
    walk(w, index + 1, hits, hit_mask, drawn, ways);
    int mask = w->mask[index], taken = 0;
    for (int count = 1; count <= w->copies[index] && drawn + count <= PICK; count++) {
        int fits = 1;
        for (int t = 0; t < TICKETS; t++)
            if (mask >> t & 1 && hits[t] >= 2) fits = 0;
        if (!fits) break;
        for (int t = 0; t < TICKETS; t++)
            if (mask >> t & 1) hits[t]++;
        taken = count;
        walk(w, index + 1, hits, hit_mask | mask, drawn + count,
             ways * choose[w->copies[index]][count]);
    }
    for (int t = 0; t < TICKETS; t++)
        if (mask >> t & 1) hits[t] -= taken;
}

static void generic_avoid(Walk *w, const int *masks, int count) {
    w->types = 0;
    int load[TICKETS] = {0};
    for (int i = 0; i < count; i++) {
        int j = 0;
        while (j < w->types && w->mask[j] != masks[i]) j++;
        if (j == w->types) {
            if (w->types == 64) die("too many shared sets");
            w->mask[w->types] = masks[i];
            w->copies[w->types++] = 0;
        }
        w->copies[j]++;
        for (int t = 0; t < TICKETS; t++) load[t] += masks[i] >> t & 1;
    }
    int used = count;
    for (int t = 0; t < TICKETS; t++) {
        if (load[t] > PICK) die("a ticket holds more than six shared numbers");
        w->private_count[t] = PICK - load[t];
        used += w->private_count[t];
    }
    if (used > NUMBERS) die("the tickets hold more than 38 numbers");
    w->unused = NUMBERS - used;
    memset(w->avoid, 0, sizeof w->avoid);
    int hits[TICKETS] = {0};
    walk(w, 0, hits, 0, 0, 1);
}

/* ---- summary of one enumeration ---- */

typedef struct {
    int shared[NUMBERS];
    int count;
    int a, b;
} Found;

typedef struct {
    int64_t structures, pair_orbits, sum_lost, at_best, at_next;
    int64_t best, next;
    int kept, sampled;
    Found found[KEEP];
} Summary;

static void add_loss(Summary *s, int64_t lost, const int *masks, int count, int a, int b) {
    s->pair_orbits++;
    s->sum_lost += lost;
    if (lost < s->best) {
        s->next = s->best;
        s->at_next = s->at_best;
        s->best = lost;
        s->at_best = 0;
        s->kept = 0;
    } else if (lost > s->best && lost < s->next) {
        s->next = lost;
        s->at_next = 0;
    }
    if (lost == s->next) s->at_next++;
    if (lost == s->best) {
        s->at_best++;
        if (s->kept < KEEP) {
            Found *f = &s->found[s->kept++];
            memcpy(f->shared, masks, (size_t)count * sizeof *masks);
            f->count = count;
            f->a = a;
            f->b = b;
        }
    }
}

static void print_masks(const int *masks, int count) {
    putchar('[');
    for (int i = 0; i < count; i++) printf("%s%d", i ? "," : "", masks[i]);
    putchar(']');
}

static void print_summary(const Summary *s) {
    printf("{\"structures\":%lld,\"pair_orbits\":%lld,\"sum_lost\":%lld,\"best_lost\":%lld,"
           "\"pairs_at_best\":%lld,\"next_lost\":%lld,\"pairs_at_next\":%lld,\"best\":[",
           (long long)s->structures, (long long)s->pair_orbits, (long long)s->sum_lost,
           (long long)s->best, (long long)s->at_best, (long long)s->next, (long long)s->at_next);
    for (int i = 0; i < s->kept; i++) {
        const Found *f = &s->found[i];
        printf("%s{\"pair\":[%d,%d],\"shared\":", i ? "," : "", f->a, f->b);
        print_masks(f->shared, f->count);
        putchar('}');
    }
    puts("]}");
}

static void new_summary(Summary *s) {
    memset(s, 0, sizeof *s);
    s->best = s->next = INT64_MAX;
}

/* ---- orbits of the zone pairs under the automorphisms of one structure ---- */

static int orbit[PAIRS];

static int orbit_root(int p) {
    while (orbit[p] != p) p = orbit[p] = orbit[orbit[p]];
    return p;
}

static void orbit_reset(void) {
    for (int p = 0; p < PAIRS; p++) orbit[p] = p;
}

static void orbit_add(const int *image) {
    for (int p = 0; p < PAIRS; p++) {
        int a = orbit_root(p);
        int b = orbit_root(pair_of[image[pair_first[p]]][image[pair_second[p]]]);
        if (a < b) orbit[b] = a;
        else orbit[a] = b;
    }
}

/* ---- orderly generation of multigraphs, one vertex at a time ---- */

static struct {
    int vertices, edges, cap, shard, shards, count;
    int m[TICKETS][TICKETS];
    int degree[TICKETS];
    int64_t prefixes;
    Summary summary;
} g;

/* 0 when some relabelling of the first k vertices is lexicographically larger. */
static int canonical(int r, int k, int *perm, int used, int collect) {
    if (r == k) {
        if (collect) orbit_add(perm);
        return 1;
    }
    for (int x = 0; x < k; x++) {
        if (used >> x & 1) continue;
        int order = 0;
        for (int c = 0; c < r; c++) {
            int moved = g.m[x][perm[c]], own = g.m[r][c];
            if (moved != own) {
                order = moved > own ? 1 : -1;
                break;
            }
        }
        if (order > 0) return 0;
        if (order == 0) {
            perm[r] = x;
            if (!canonical(r + 1, k, perm, used | 1 << x, collect)) return 0;
        }
    }
    return 1;
}

static void sample_losses(const int *losses) {
    printf("{\"sample\":[");
    for (int p = 0; p < PAIRS; p++)
        printf("%s%d", p ? "," : "", g.m[pair_first[p]][pair_second[p]]);
    printf("],\"lost\":[");
    for (int p = 0; p < PAIRS; p++) printf("%s%d", p ? "," : "", losses[p]);
    puts("]}");
}

static void leaf(void) {
    int perm[TICKETS];
    g.summary.structures++;
    if (!g.count) {
        printf("{\"graph\":[");
        for (int j = 1, first = 1; j < g.vertices; j++)
            for (int i = 0; i < j; i++, first = 0) printf("%s%d", first ? "" : ",", g.m[i][j]);
        puts("]}");
        return;
    }
    orbit_reset();
    canonical(0, TICKETS, perm, 0, 1);
    Fours fours;
    count_fours(g.m, &fours);
    int64_t single[TICKETS], total = 0;
    for (int t = 0; t < TICKETS; t++) total += single[t] = fast_avoid(g.m, &fours, t, -1);
    int masks[NUMBERS], count = 0;
    for (int p = 0; p < PAIRS; p++)
        for (int c = 0; c < g.m[pair_first[p]][pair_second[p]]; c++) masks[count++] = set_mask[TICKETS + p];
    int sample = g.summary.structures % SAMPLE_EVERY == 1;
    int losses[PAIRS];
    for (int p = 0; p < PAIRS; p++) {
        if (orbit_root(p) != p && !sample) continue;
        int a = pair_first[p], b = pair_second[p];
        int64_t lost = total - single[a] - single[b] + fast_avoid(g.m, &fours, a, b);
        losses[p] = (int)lost;
        if (orbit_root(p) == p) add_loss(&g.summary, lost, masks, count, a, b);
    }
    if (sample) sample_losses(losses);
}

static void add_vertex(int j, int edges);

static void column(int j, int i, int edges) {
    if (i == j) {
        int left = g.edges - edges, future = g.vertices - j - 1, spare = 0;
        for (int v = 0; v <= j; v++) spare += g.cap - g.degree[v];
        /* Every later edge has a later endpoint. */
        if (left > g.cap * future || 2 * left > g.cap * future + spare) return;
        if (future == 0 && left) return;
        int perm[TICKETS];
        if (!canonical(0, j + 1, perm, 0, 0)) return;
        if (j + 1 == SHARD_DEPTH && g.prefixes++ % g.shards != g.shard) return;
        add_vertex(j + 1, edges);
        return;
    }
    /* The canonical order starts with a heaviest edge. */
    int top = g.cap - g.degree[i];
    if (j > 1 && g.m[0][1] < top) top = g.m[0][1];
    if (g.cap - g.degree[j] < top) top = g.cap - g.degree[j];
    if (g.edges - edges < top) top = g.edges - edges;
    for (int v = top; v >= 0; v--) {
        g.m[i][j] = g.m[j][i] = v;
        g.degree[i] += v;
        g.degree[j] += v;
        column(j, i + 1, edges + v);
        g.degree[i] -= v;
        g.degree[j] -= v;
        g.m[i][j] = g.m[j][i] = 0;
    }
}

static void add_vertex(int j, int edges) {
    if (j == g.vertices) {
        leaf();
        return;
    }
    column(j, 0, edges);
}

static void run_graphs(char **argv) {
    g.vertices = atoi(argv[2]);
    g.edges = atoi(argv[3]);
    g.cap = atoi(argv[4]);
    g.shard = atoi(argv[5]);
    g.shards = atoi(argv[6]);
    g.count = strcmp(argv[7], "count") == 0;
    if (g.vertices < SHARD_DEPTH || g.vertices > TICKETS || g.cap > PICK || g.cap < 1 ||
        g.shards < 1 || g.shard < 0 || g.shard >= g.shards || (g.count && g.vertices != TICKETS))
        die("unsupported graph request");
    new_summary(&g.summary);
    if (g.count) init_fast();
    add_vertex(1, 0);
    print_summary(&g.summary);
}

/* ---- completions of the shared sets of size three or more ---- */

static struct {
    int base[NUMBERS];
    int base_count, edges, needy;
    int allowed[PAIRS];
    int residual[TICKETS];
    int x[PAIRS];
    int perms;
    int (*image)[TICKETS];  /* ticket permutations of the group */
    int (*moved)[PAIRS];    /* the same, acting on pair positions */
    int *active[PAIRS + 1];
    int *pointer[PAIRS + 1];
    int live[PAIRS + 1];
    Walk walk;
    Summary summary;
} c;

static void completion_leaf(void) {
    int masks[NUMBERS];
    memcpy(masks, c.base, (size_t)c.base_count * sizeof *masks);
    int count = c.base_count;
    for (int p = 0; p < PAIRS; p++)
        for (int k = 0; k < c.x[p]; k++) masks[count++] = set_mask[TICKETS + p];
    c.summary.structures++;
    orbit_reset();
    for (int i = 0; i < c.live[PAIRS]; i++) orbit_add(c.image[c.active[PAIRS][i]]);
    generic_avoid(&c.walk, masks, count);
    int64_t total = 0;
    for (int t = 0; t < TICKETS; t++) total += c.walk.avoid[t];
    for (int p = 0; p < PAIRS; p++) {
        if (orbit_root(p) != p) continue;
        int64_t lost = total - c.walk.avoid[pair_first[p]] - c.walk.avoid[pair_second[p]] +
                       c.walk.avoid[TICKETS + p];
        add_loss(&c.summary, lost, masks, count, pair_first[p], pair_second[p]);
    }
}

/* Keep the permutations that can still beat x; 0 when one already does. */
static int still_canonical(int depth) {
    int n = 0;
    for (int i = 0; i < c.live[depth - 1]; i++) {
        int perm = c.active[depth - 1][i], at = c.pointer[depth - 1][i], beaten = 0;
        while (at < depth && c.moved[perm][at] < depth) {
            int other = c.x[c.moved[perm][at]], own = c.x[at];
            if (other > own) return 0;
            if (other < own) {
                beaten = 1;
                break;
            }
            at++;
        }
        if (beaten) continue;
        c.active[depth][n] = perm;
        c.pointer[depth][n++] = at;
    }
    c.live[depth] = n;
    return 1;
}

static void complete(int position, int left) {
    if (position == PAIRS) {
        if (left == 0) completion_leaf();
        return;
    }
    int a = pair_first[position], b = pair_second[position];
    int top = c.allowed[position] ? left : 0;
    if (c.residual[a] < top) top = c.residual[a];
    if (c.residual[b] < top) top = c.residual[b];
    for (int v = top; v >= 0; v--) {
        c.x[position] = v;
        c.residual[a] -= v;
        c.residual[b] -= v;
        int missing = 0, fine = 1;
        for (int t = 0; t < TICKETS; t++)
            if (c.needy >> t & 1) missing += c.residual[t];
        /* A needy ticket must be full after its last pair position. */
        if (b == TICKETS - 1 && c.needy >> a & 1 && c.residual[a]) fine = 0;
        if (position == PAIRS - 1 && c.needy >> b & 1 && c.residual[b]) fine = 0;
        if (fine && missing <= 2 * (left - v) && still_canonical(position + 1))
            complete(position + 1, left - v);
        c.residual[a] += v;
        c.residual[b] += v;
        c.x[position] = 0;
    }
}

static int read_int(void) {
    int value;
    if (scanf("%d", &value) != 1) die("truncated input");
    return value;
}

/* Input: shared-set count, the masks, permutation count, the permutations. */
static void run_completions(void) {
    c.base_count = read_int();
    int extra = 0;
    for (int t = 0; t < TICKETS; t++) c.residual[t] = PICK;
    for (int i = 0; i < c.base_count; i++) {
        int mask = c.base[i] = read_int(), size = __builtin_popcount((unsigned)mask);
        extra += size - 1;
        c.needy |= mask;
        for (int t = 0; t < TICKETS; t++)
            if (mask >> t & 1) c.residual[t]--;
    }
    c.edges = 6 * TICKETS - NUMBERS - extra;
    for (int p = 0; p < PAIRS; p++) {
        c.allowed[p] = 1;
        for (int i = 0; i < c.base_count; i++)
            if (__builtin_popcount((unsigned)c.base[i]) >= 4 &&
                (c.base[i] & set_mask[TICKETS + p]) == set_mask[TICKETS + p])
                c.allowed[p] = 0;
    }
    c.perms = read_int();
    c.image = malloc((size_t)c.perms * sizeof *c.image);
    c.moved = malloc((size_t)c.perms * sizeof *c.moved);
    for (int d = 0; d <= PAIRS; d++) {
        c.active[d] = malloc((size_t)c.perms * sizeof(int));
        c.pointer[d] = malloc((size_t)c.perms * sizeof(int));
        if (!c.active[d] || !c.pointer[d]) die("out of memory");
    }
    if (!c.image || !c.moved) die("out of memory");
    for (int i = 0; i < c.perms; i++) {
        for (int t = 0; t < TICKETS; t++) c.image[i][t] = read_int();
        for (int p = 0; p < PAIRS; p++)
            c.moved[i][p] = pair_of[c.image[i][pair_first[p]]][c.image[i][pair_second[p]]];
        c.active[0][i] = i;
        c.pointer[0][i] = 0;
    }
    c.live[0] = c.perms;
    new_summary(&c.summary);
    if (c.edges >= 0) complete(0, c.edges);
    print_summary(&c.summary);
}

/* ---- counting on request ---- */

static void print_avoid(const int64_t *avoid) {
    for (int s = 0; s < SETS; s++) printf("%s%lld", s ? " " : "", (long long)avoid[s]);
    putchar('\n');
}

static void run_fast(void) {
    init_fast();
    for (;;) {
        int m[TICKETS][TICKETS] = {{0}}, value, load[TICKETS] = {0};
        for (int p = 0; p < PAIRS; p++) {
            if (scanf("%d", &value) != 1) {
                if (p) die("truncated graph");
                return;
            }
            m[pair_first[p]][pair_second[p]] = m[pair_second[p]][pair_first[p]] = value;
            load[pair_first[p]] += value;
            load[pair_second[p]] += value;
            if (value < 0 || load[pair_first[p]] > PICK || load[pair_second[p]] > PICK)
                die("degree above six");
        }
        Fours fours;
        count_fours(m, &fours);
        int64_t avoid[SETS];
        for (int t = 0; t < TICKETS; t++) avoid[t] = fast_avoid(m, &fours, t, -1);
        for (int p = 0; p < PAIRS; p++)
            avoid[TICKETS + p] = fast_avoid(m, &fours, pair_first[p], pair_second[p]);
        print_avoid(avoid);
    }
}

static void run_generic(void) {
    static Walk w;
    int count;
    while (scanf("%d", &count) == 1) {
        int masks[NUMBERS];
        if (count < 0 || count > NUMBERS) die("bad shared-set count");
        for (int i = 0; i < count; i++) masks[i] = read_int();
        generic_avoid(&w, masks, count);
        print_avoid(w.avoid);
    }
}

int main(int argc, char **argv) {
    init_common();
    if (argc == 8 && strcmp(argv[1], "graphs") == 0) run_graphs(argv);
    else if (argc == 2 && strcmp(argv[1], "completions") == 0) run_completions();
    else if (argc == 2 && strcmp(argv[1], "fast") == 0) run_fast();
    else if (argc == 2 && strcmp(argv[1], "generic") == 0) run_generic();
    else die("usage: graphs V E CAP SHARD SHARDS count|list | completions | fast | generic");
    return 0;
}

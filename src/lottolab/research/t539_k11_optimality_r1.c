/*
 * Enumeration and exact counting helper of t539_k11_optimality_r1.py (task GAP2).
 *
 * A 539 layout is described by the ticket set E_x of every number x. A draw (a
 * D-set of the N numbers) loses exactly when no ticket holds two of its numbers,
 * i.e. its numbers have pairwise disjoint ticket sets. A structure lists the
 * ticket sets of the numbers on two or more tickets; private numbers fill each
 * ticket to T and the rest of the N numbers are unused.
 *
 *   graphs V E CAP N T D SHARD SHARDS count|list
 *       Orderly generation of the loopless multigraphs on V vertices with E
 *       edges and degree at most CAP (numbers on exactly two tickets), one per
 *       isomorphism class: the largest column-wise pair vector. "count" prints
 *       a JSON summary with the exact losses, "list" every graph.
 *   completions V CAP N T D count
 *       Reads heavy families (stdin lines: k, set count, masks, automorphism
 *       count, automorphisms as k images each) and generates every way to add
 *       the numbers on two tickets, one per class under Aut(F) x Sym(rest).
 *       Heavy tickets carry exactly T shared numbers, the rest at most CAP, and
 *       no pair lies inside a heavy set of size four or more (compression).
 *   loss N T D
 *       Reads "V count mask ..." lines and prints the exact loss of each.
 *   brute N T D K
 *       Smallest loss over every multiset of K tickets, by listing them all.
 *
 * Pair positions are ordered by columns: (0,1), (0,2), (1,2), (0,3), ...
 */
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

enum { MAXV = 16, SHARD_DEPTH = 5, KEEP = 64, TOPS = 24 };

static int64_t choose[128][16];

static void die(const char *message) {
    fprintf(stderr, "%s\n", message);
    exit(2);
}

static void init_choose(void) {
    for (int n = 0; n < 128; n++) {
        choose[n][0] = 1;
        for (int k = 1; k < 16; k++) choose[n][k] = n ? choose[n - 1][k - 1] + choose[n - 1][k] : 0;
    }
}

static int64_t binom(int n, int k) { return (n < 0 || k < 0 || k > n) ? 0 : choose[n][k]; }

/* ---- exact loss of a multigraph structure ---- */

static struct {
    int n, t, d;          /* numbers, ticket size, draw size */
    int v;                /* tickets */
    int p[MAXV];          /* private numbers per ticket */
    int unused;
    int ea[MAXV * MAXV], eb[MAXV * MAXV], em[MAXV * MAXV], ne;
} L;

static int64_t loss_total;

static void matching_walk(int from, int covered, int size, int64_t weight, const int64_t *comp) {
    /* comp: elementary symmetric e_r of the private counts of uncovered tickets. */
    int64_t here = 0;
    for (int r = 0; r + size <= L.d; r++) here += comp[r] * binom(L.unused, L.d - size - r);
    loss_total += weight * here;
    if (size == L.d) return;
    for (int e = from; e < L.ne; e++) {
        int a = L.ea[e], b = L.eb[e];
        if ((covered >> a & 1) || (covered >> b & 1)) continue;
        int64_t next[16], tmp[16];
        int pa = L.p[a], pb = L.p[b];
        tmp[0] = comp[0];
        for (int r = 1; r <= L.d; r++) tmp[r] = comp[r] - pa * tmp[r - 1];
        next[0] = tmp[0];
        for (int r = 1; r <= L.d; r++) next[r] = tmp[r] - pb * next[r - 1];
        matching_walk(e + 1, covered | 1 << a | 1 << b, size + 1, weight * L.em[e], next);
    }
}

static int64_t graph_loss(int v, int m[MAXV][MAXV], int edges) {
    L.v = v;
    L.ne = 0;
    int privates = 0;
    for (int a = 0; a < v; a++) {
        int deg = 0;
        for (int b = 0; b < v; b++) deg += m[a][b];
        L.p[a] = L.t - deg;
        if (L.p[a] < 0) die("degree above ticket size");
        privates += L.p[a];
        for (int b = a + 1; b < v; b++)
            if (m[a][b]) {
                L.ea[L.ne] = a;
                L.eb[L.ne] = b;
                L.em[L.ne] = m[a][b];
                L.ne++;
            }
    }
    L.unused = L.n - edges - privates;
    if (L.unused < 0) return -1; /* needs more than N numbers */
    int64_t comp[16] = {0};
    comp[0] = 1;
    for (int a = 0; a < v; a++)
        for (int r = L.d; r >= 1; r--) comp[r] += L.p[a] * comp[r - 1];
    loss_total = 0;
    matching_walk(0, 0, 0, 1, comp);
    return loss_total;
}

/* ---- generic loss: any shared sets (walk the shared numbers of the draw) ---- */

static int gs_mask[256], gs_count;
static int64_t gs_total;

static void generic_walk(int from, int covered, int size, int64_t weight, const int64_t *comp) {
    int64_t here = 0;
    for (int r = 0; r + size <= L.d; r++) here += comp[r] * binom(L.unused, L.d - size - r);
    gs_total += weight * here;
    if (size == L.d) return;
    for (int s = from; s < gs_count; s++) {
        int mask = gs_mask[s];
        if (covered & mask) continue;
        int64_t next[16];
        memcpy(next, comp, sizeof next);
        for (int a = 0; a < L.v; a++)
            if (mask >> a & 1) {
                int64_t tmp[16];
                tmp[0] = next[0];
                for (int r = 1; r <= L.d; r++) tmp[r] = next[r] - L.p[a] * tmp[r - 1];
                memcpy(next, tmp, sizeof tmp);
            }
        generic_walk(s + 1, covered | mask, size + 1, weight, next);
    }
}

static int64_t generic_loss(int v, const int *masks, int count) {
    L.v = v;
    int load[MAXV] = {0}, incid = 0, privates = 0;
    for (int s = 0; s < count; s++)
        for (int a = 0; a < v; a++)
            if (masks[s] >> a & 1) load[a]++, incid++;
    for (int a = 0; a < v; a++) {
        L.p[a] = L.t - load[a];
        if (L.p[a] < 0) return -2;
        privates += L.p[a];
    }
    L.unused = L.n - count - privates;
    if (L.unused < 0) return -1;
    gs_count = count;
    memcpy(gs_mask, masks, sizeof(int) * (size_t)count);
    int64_t comp[16] = {0};
    comp[0] = 1;
    for (int a = 0; a < v; a++)
        for (int r = L.d; r >= 1; r--) comp[r] += L.p[a] * comp[r - 1];
    gs_total = 0;
    generic_walk(0, 0, 0, 1, comp);
    (void)incid;
    return gs_total;
}

/* ---- summary ---- */

typedef struct {
    int64_t structures, infeasible;
    uint64_t loss_sum;
    int64_t top_loss[TOPS], top_count[TOPS];
    int tops;
    int kept;
    char keep[KEEP][512];
} Summary;

static void add_loss(Summary *s, int64_t lost, const char *text) {
    int i = 0;
    while (i < s->tops && s->top_loss[i] < lost) i++;
    if (i < s->tops && s->top_loss[i] == lost) {
        s->top_count[i]++;
    } else if (i < TOPS) {
        int last = s->tops < TOPS ? s->tops : TOPS - 1;
        for (int j = last; j > i; j--) {
            s->top_loss[j] = s->top_loss[j - 1];
            s->top_count[j] = s->top_count[j - 1];
        }
        s->top_loss[i] = lost;
        s->top_count[i] = 1;
        if (s->tops < TOPS) s->tops++;
        if (i == 0) s->kept = 0;
    } else {
        return;
    }
    if (i == 0 && s->kept < KEEP) {
        strncpy(s->keep[s->kept], text, 511);
        s->keep[s->kept][511] = 0;
        s->kept++;
    }
}

static void print_summary(const Summary *s) {
    printf("{\"structures\":%lld,\"infeasible\":%lld,\"loss_sum\":%llu,\"tops\":[", (long long)s->structures,
           (long long)s->infeasible, (unsigned long long)s->loss_sum);
    for (int i = 0; i < s->tops; i++)
        printf("%s[%lld,%lld]", i ? "," : "", (long long)s->top_loss[i], (long long)s->top_count[i]);
    printf("],\"best\":[");
    for (int i = 0; i < s->kept; i++) printf("%s\"%s\"", i ? "," : "", s->keep[i]);
    puts("]}");
}

/* ---- orderly generation of multigraphs, one vertex at a time ---- */

static struct {
    int vertices, edges, cap, shard, shards, count;
    int m[MAXV][MAXV];
    int degree[MAXV];
    int64_t prefixes;
    Summary summary;
} g;

/* 0 when some relabelling of the first k vertices is lexicographically larger. */
static int canonical(int r, int k, int *perm, int used) {
    if (r == k) return 1;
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
            if (!canonical(r + 1, k, perm, used | 1 << x)) return 0;
        }
    }
    return 1;
}

static void graph_text(char *buffer, size_t size) {
    size_t at = 0;
    for (int j = 1; j < g.vertices; j++)
        for (int i = 0; i < j; i++)
            at += (size_t)snprintf(buffer + at, size - at, "%s%d", (i == 0 && j == 1) ? "" : ",", g.m[i][j]);
}

static void leaf(void) {
    char text[512];
    g.summary.structures++;
    if (!g.count) {
        graph_text(text, sizeof text);
        printf("{\"graph\":[%s]}\n", text);
        return;
    }
    int64_t lost = graph_loss(g.vertices, g.m, g.edges);
    if (lost < 0) {
        g.summary.infeasible++;
        return;
    }
    g.summary.loss_sum += (uint64_t)lost;
    if (g.summary.tops < TOPS || lost <= g.summary.top_loss[g.summary.tops - 1]) {
        graph_text(text, sizeof text);
        add_loss(&g.summary, lost, text);
    }
}

static void add_vertex(int j, int edges);

static void column(int j, int i, int edges) {
    if (i == j) {
        int left = g.edges - edges, future = g.vertices - j - 1, spare = 0;
        for (int v = 0; v <= j; v++) spare += g.cap - g.degree[v];
        /* Every later edge has a later endpoint. */
        if (left > g.cap * future || 2 * left > g.cap * future + spare) return;
        if (future == 0 && left) return;
        int perm[MAXV];
        if (!canonical(0, j + 1, perm, 0)) return;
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

static void new_summary(Summary *s) { memset(s, 0, sizeof *s); }

static void run_graphs(char **argv) {
    g.vertices = atoi(argv[2]);
    g.edges = atoi(argv[3]);
    g.cap = atoi(argv[4]);
    L.n = atoi(argv[5]);
    L.t = atoi(argv[6]);
    L.d = atoi(argv[7]);
    g.shard = atoi(argv[8]);
    g.shards = atoi(argv[9]);
    g.count = strcmp(argv[10], "count") == 0;
    if ((g.vertices < SHARD_DEPTH && g.shards > 1) || g.vertices > MAXV || g.cap > L.t || g.cap < 1 || g.shards < 1 ||
        g.shard < 0 || g.shard >= g.shards || L.d > 15 || L.n > 127)
        die("unsupported graph request");
    new_summary(&g.summary);
    add_vertex(1, 0);
    if (g.count) print_summary(&g.summary);
    else printf("{\"structures\":%lld}\n", (long long)g.summary.structures);
}

static void run_loss(char **argv) {
    L.n = atoi(argv[2]);
    L.t = atoi(argv[3]);
    L.d = atoi(argv[4]);
    int v, count;
    while (scanf("%d %d", &v, &count) == 2) {
        int masks[256];
        if (count > 256 || v > MAXV) die("too large");
        for (int s = 0; s < count; s++)
            if (scanf("%d", &masks[s]) != 1) die("bad input");
        printf("%lld\n", (long long)generic_loss(v, masks, count));
    }
}


/* ---- completions of a heavy family (sets of size >= 3 on tickets 0..k-1) ----
 * Pairs are added by orderly generation under Aut(F) x Sym(rest): the canonical
 * form is the largest column-wise pair vector over that group. Heavy tickets
 * reach exactly T shared numbers (compression), the rest at most CAP. A pair
 * inside a heavy set of size >= 4 is forbidden (compression). */

static struct {
    int vertices, k, edges, fam_count, auts, count;
    int fam[64];
    int aut[800][MAXV];
    int cap[MAXV], forbid[MAXV][MAXV];
    int m[MAXV][MAXV], degree[MAXV];
    int live[800], nlive;
    Summary summary;
} c;

static int rest_canonical(int r, int j, int *perm, int used) {
    if (r > j) return 1;
    for (int x = c.k; x <= j; x++) {
        if (used >> x & 1) continue;
        int order = 0;
        for (int q = 0; q < r; q++) {
            int moved = c.m[x][perm[q]], own = c.m[r][q];
            if (moved != own) {
                order = moved > own ? 1 : -1;
                break;
            }
        }
        if (order > 0) return 0;
        if (order == 0) {
            perm[r] = x;
            if (!rest_canonical(r + 1, j, perm, used | 1 << x)) return 0;
        }
    }
    return 1;
}

static int prefix_canonical(int j) {
    for (int a = 0; a < c.nlive; a++) {
        int perm[MAXV];
        for (int q = 0; q < c.k; q++) perm[q] = c.aut[c.live[a]][q];
        if (!rest_canonical(c.k, j, perm, 0)) return 0;
    }
    return 1;
}

static void completion_leaf(void) {
    for (int t = 0; t < c.k; t++)
        if (c.degree[t] != c.cap[t]) return;
    c.summary.structures++;
    if (!c.count) return;
    int masks[256], n = 0;
    for (int s = 0; s < c.fam_count; s++) masks[n++] = c.fam[s];
    for (int a = 0; a < c.vertices; a++)
        for (int b = a + 1; b < c.vertices; b++)
            for (int u = 0; u < c.m[a][b]; u++) masks[n++] = 1 << a | 1 << b;
    int64_t lost = generic_loss(c.vertices, masks, n);
    if (lost < 0) {
        c.summary.infeasible++;
        return;
    }
    c.summary.loss_sum += (uint64_t)lost;
    if (c.summary.tops < TOPS || lost <= c.summary.top_loss[c.summary.tops - 1]) {
        char text[512];
        size_t at = 0;
        for (int s = 0; s < n; s++) at += (size_t)snprintf(text + at, sizeof text - at, "%s%d", s ? " " : "", masks[s]);
        add_loss(&c.summary, lost, text);
    }
}

static void completion_vertex(int j, int edges);

static void completion_column(int j, int i, int edges) {
    if (i == j) {
        int left = c.edges - edges, spare = 0, future = 0, need = 0;
        for (int v = 0; v <= j; v++) spare += c.cap[v] - c.degree[v];
        for (int v = j + 1; v < c.vertices; v++) future += c.cap[v];
        for (int v = 0; v < c.k && v <= j; v++) need += c.cap[v] - c.degree[v];
        if (j >= c.k - 1) {
            /* Every later edge has a later endpoint, and gives a heavy ticket at most one. */
            if (left > future || 2 * left > future + spare || need > left) return;
            if (j == c.vertices - 1 && left) return;
        }
        if (j == c.k - 1) {
            /* Heavy block complete: keep it only if no automorphism of F enlarges it. */
            c.nlive = 0;
            for (int a = 0; a < c.auts; a++) {
                int order = 0;
                for (int q = 1; q < c.k && !order; q++)
                    for (int p = 0; p < q; p++) {
                        int moved = c.m[c.aut[a][p]][c.aut[a][q]], own = c.m[p][q];
                        if (moved != own) {
                            order = moved > own ? 1 : -1;
                            break;
                        }
                    }
                if (order > 0) return;
                if (order == 0) c.live[c.nlive++] = a;
            }
        } else if (j >= c.k) {
            if (!prefix_canonical(j)) return;
        }
        completion_vertex(j + 1, edges);
        return;
    }
    int top = c.cap[i] - c.degree[i];
    if (c.cap[j] - c.degree[j] < top) top = c.cap[j] - c.degree[j];
    if (c.edges - edges < top) top = c.edges - edges;
    if (c.forbid[i][j]) top = 0;
    for (int v = top; v >= 0; v--) {
        c.m[i][j] = c.m[j][i] = v;
        c.degree[i] += v;
        c.degree[j] += v;
        completion_column(j, i + 1, edges + v);
        c.degree[i] -= v;
        c.degree[j] -= v;
        c.m[i][j] = c.m[j][i] = 0;
    }
}

static void completion_vertex(int j, int edges) {
    if (j == c.vertices) {
        completion_leaf();
        return;
    }
    completion_column(j, 0, edges);
}

/* completions V CAP N T D MODE; stdin: k, family count, masks, aut count, perms (k each). */
static void run_completions(char **argv) {
    c.vertices = atoi(argv[2]);
    int cap = atoi(argv[3]);
    L.n = atoi(argv[4]);
    L.t = atoi(argv[5]);
    L.d = atoi(argv[6]);
    c.count = strcmp(argv[7], "count") == 0;
    int extra = L.t * c.vertices - L.n;
    while (scanf("%d %d", &c.k, &c.fam_count) == 2) {
        int h = 0, load[MAXV] = {0};
        for (int s = 0; s < c.fam_count; s++) {
            if (scanf("%d", &c.fam[s]) != 1) die("bad family");
            h += __builtin_popcount((unsigned)c.fam[s]) - 1;
            for (int t = 0; t < c.k; t++)
                if (c.fam[s] >> t & 1) load[t]++;
        }
        if (scanf("%d", &c.auts) != 1 || c.auts > 800) die("bad automorphisms");
        for (int a = 0; a < c.auts; a++)
            for (int q = 0; q < c.k; q++)
                if (scanf("%d", &c.aut[a][q]) != 1) die("bad permutation");
        memset(c.forbid, 0, sizeof c.forbid);
        for (int s = 0; s < c.fam_count; s++)
            if (__builtin_popcount((unsigned)c.fam[s]) >= 4)
                for (int a = 0; a < c.k; a++)
                    for (int b = 0; b < c.k; b++)
                        if (a != b && (c.fam[s] >> a & 1) && (c.fam[s] >> b & 1)) c.forbid[a][b] = 1;
        for (int t = 0; t < c.vertices; t++) c.cap[t] = t < c.k ? L.t - load[t] : cap;
        c.edges = extra - h;
        memset(c.m, 0, sizeof c.m);
        memset(c.degree, 0, sizeof c.degree);
        new_summary(&c.summary);
        if (c.edges >= 0) completion_vertex(1, 0);
        printf("{\"k\":%d,\"family\":[", c.k);
        for (int s = 0; s < c.fam_count; s++) printf("%s%d", s ? "," : "", c.fam[s]);
        puts("]}");
        print_summary(&c.summary);
        fflush(stdout);
    }
}

/* ---- brute force over every multiset of K tickets (reduced scales) ---- */

static int bt_tickets, bt_draws, bt_k;
static uint32_t *bt_ticket, *bt_draw;
static uint8_t *bt_lost;
static int64_t bt_best, bt_layouts;

static void bt_subsets(int n, int k, int start, uint32_t mask, int count, uint32_t *out, int *found) {
    if (count == k) {
        out[(*found)++] = mask;
        return;
    }
    for (int i = start; i < n; i++) bt_subsets(n, k, i + 1, mask | 1u << i, count + 1, out, found);
}

static void bt_walk(int depth, int from) {
    uint8_t *here = bt_lost + (size_t)depth * (size_t)bt_draws;
    if (depth == bt_k) {
        int64_t lost = 0;
        for (int d = 0; d < bt_draws; d++) lost += here[d];
        bt_layouts++;
        if (bt_best < 0 || lost < bt_best) bt_best = lost;
        return;
    }
    uint8_t *next = here + bt_draws;
    for (int t = from; t < bt_tickets; t++) {
        for (int d = 0; d < bt_draws; d++)
            next[d] = here[d] && __builtin_popcount(bt_ticket[t] & bt_draw[d]) < 2;
        bt_walk(depth + 1, t);
    }
}

static void run_brute(char **argv) {
    int n = atoi(argv[2]), t = atoi(argv[3]), d = atoi(argv[4]);
    bt_k = atoi(argv[5]);
    if (n < 1 || n > 16 || t < 1 || t > n || d < 1 || d > n || bt_k < 1 || bt_k > 12) die("unsupported brute request");
    bt_ticket = malloc(sizeof(uint32_t) * (size_t)binom(n, t));
    bt_draw = malloc(sizeof(uint32_t) * (size_t)binom(n, d));
    bt_tickets = bt_draws = 0;
    bt_subsets(n, t, 0, 0, 0, bt_ticket, &bt_tickets);
    bt_subsets(n, d, 0, 0, 0, bt_draw, &bt_draws);
    bt_lost = malloc((size_t)(bt_k + 1) * (size_t)bt_draws);
    memset(bt_lost, 1, (size_t)bt_draws);
    bt_best = -1;
    bt_layouts = 0;
    bt_walk(0, 0);
    printf("{\"layouts\":%lld,\"min_lost\":%lld}\n", (long long)bt_layouts, (long long)bt_best);
}

int main(int argc, char **argv) {
    init_choose();
    if (argc >= 11 && strcmp(argv[1], "graphs") == 0) run_graphs(argv);
    else if (argc >= 5 && strcmp(argv[1], "loss") == 0) run_loss(argv);
    else if (argc >= 8 && strcmp(argv[1], "completions") == 0) run_completions(argv);
    else if (argc >= 6 && strcmp(argv[1], "brute") == 0) run_brute(argv);
    else die("usage: graphs | completions | loss | brute (see the header)");
    return 0;
}

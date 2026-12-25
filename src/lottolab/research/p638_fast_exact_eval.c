/*
 * Fast exact incremental objective + tabu search for Power Lotto layouts (task PWF).
 *
 * Pure combinatorics: no draw history, no database. A ticket (T, z) wins on a draw
 * (6-set D of 1..38, zone d in 1..8) iff |T & D| >= 3, or |T & D| >= 1 and z == d.
 *   loss = sum_s N(U_s), U_s = union of tickets in zone s,
 *   N(X) = #{6-sets D not 3-covered by any ticket, D & X = 0}.
 *
 * Derived tables (all from cnt6 = per-6-set number of 3-covering tickets):
 *   VV[r4(Q)].v[0|1] : 703-bit pair bitmap of {y1,y2} with cnt6(Q+pair) == 0 | == 1
 *   c1..c5, c0       : #uncovered 6-sets containing a given 1..5-set / in total.
 * Number move (ticket t: a -> b, zone z, R = T - a), exact delta =
 *   3x-counted pair-bitmap sums over D = {a|b} + pair(R) + 3 numbers outside R+a+b,
 *   weighted by #zones s != z avoiding D, plus n(a) - n(b) by inclusion-exclusion,
 *   n(x) = #{uncovered D: x in D, D & (U_z - T + R + other) = 0}.
 * Zone swaps / moves: N(X) by inclusion-exclusion over subsets of X.
 * Checks: `selftest` compares every delta with an independent direct full count;
 * `tabu` re-counts directly at every restart and at the end (exit 3 on mismatch).
 *
 * usage: verify K file | selftest K file n seed | bench K file secs | local K file |
 *        tabu K start budget_cpu_s seed out_file fixed|free [stall_iterations]
 */
#define _POSIX_C_SOURCE 200809L
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <time.h>
#if defined(__AVX512F__) && defined(__AVX512VPOPCNTDQ__)
#define PWF_AVX512 1
#include <immintrin.h>
#endif

#define N 38
#define DR 2760681
#define D5 501942
#define D4 73815
#define D3 8436
#define D2 703
#define MAXK 24
#define ALL ((1ULL << N) - 1ULL)

static int C[N + 1][8];
static uint8_t cnt6[DR];
#define PW 16
static uint8_t c5[D5];
typedef struct { uint64_t v[2][PW]; } VRow;
static VRow VV[D4] __attribute__((aligned(64)));
#define V0 0
#define V1 1
static int32_t c1[N], c2[D2], c3[D3], c4[D4];
static int64_t c0;

static int K;
static uint64_t tk[MAXK];
static int zn[MAXK];
static uint64_t U[9];
static int64_t Nz[9];
static int64_t loss;

static uint64_t rs = 88172645463325252ULL;
static inline uint64_t rnd(void) { rs ^= rs << 13; rs ^= rs >> 7; rs ^= rs << 17; return rs; }
static inline int below(int n) { return (int)(rnd() % (uint64_t)n); }
static inline double unit(void) { return (double)(rnd() >> 11) * (1.0 / 9007199254740992.0); }
static double cpu(void) {
    struct rusage u; getrusage(RUSAGE_SELF, &u);
    return (double)u.ru_utime.tv_sec + 1e-6 * (double)u.ru_utime.tv_usec;
}

static inline uint32_t rank_mask(uint64_t m) {
    uint32_t r = 0; int i = 0;
    while (m) { int x = __builtin_ctzll(m); r += (uint32_t)C[x][++i]; m &= m - 1; }
    return r;
}

static void zone_unions(void) {
    memset(U, 0, sizeof U);
    for (int t = 0; t < K; t++) U[zn[t]] |= tk[t];
}

/* ---------- independent direct full count (no derived tables) ---------- */
static int64_t direct_full(void) {
    uint64_t UU[9] = {0};
    for (int t = 0; t < K; t++) UU[zn[t]] |= tk[t];
    int64_t L = 0;
    int d[6];
    for (d[5] = 5; d[5] < N; d[5]++)
    for (d[4] = 4; d[4] < d[5]; d[4]++)
    for (d[3] = 3; d[3] < d[4]; d[3]++)
    for (d[2] = 2; d[2] < d[3]; d[2]++)
    for (d[1] = 1; d[1] < d[2]; d[1]++) {
        uint64_t hi = (1ULL << d[5]) | (1ULL << d[4]) | (1ULL << d[3]) | (1ULL << d[2]) | (1ULL << d[1]);
        for (d[0] = 0; d[0] < d[1]; d[0]++) {
            uint64_t m = hi | (1ULL << d[0]);
            int cov = 0;
            for (int t = 0; t < K; t++) if (__builtin_popcountll(m & tk[t]) >= 3) { cov = 1; break; }
            if (cov) continue;
            for (int s = 1; s <= 8; s++) L += !(m & UU[s]);
        }
    }
    return L;
}

/* ---------- derived-table maintenance ---------- */
static inline uint32_t r5_without(const int *d, int i);
static inline void upd_uncov(const int *d, int dl) {
    c0 += dl;
    for (int i = 0; i < 6; i++) c5[r5_without(d, i)] += (uint8_t)dl;
    for (int i = 0; i < 6; i++) {
        c1[d[i]] += dl;
        for (int j = i + 1; j < 6; j++) {
            int r2 = d[i] + C[d[j]][2];
            c2[r2] += dl;
            for (int k = j + 1; k < 6; k++) {
                int r3 = r2 + C[d[k]][3];
                c3[r3] += dl;
                for (int l = k + 1; l < 6; l++) c4[r3 + C[d[l]][4]] += dl;
            }
        }
    }
}

/* rank5 of D minus d[i], for sorted d */
static inline uint32_t r5_without(const int *d, int i) {
    uint32_t r = 0;
    for (int j = 0; j < i; j++) r += (uint32_t)C[d[j]][j + 1];
    for (int j = i + 1; j < 6; j++) r += (uint32_t)C[d[j]][j];
    return r;
}

/* flip bits for all 15 (4-subset, complementary pair) splits of sorted d.
   which: bit0 -> plane 0 (uncovered), bit1 -> plane 1 (cnt==1); on0/on1 = new values */
static inline void vec_upd(const int *d, int which, int on0, int on1) {
    int T[6][3];
    for (int i = 0; i < 6; i++) for (int k = 0; k < 3; k++) T[i][k] = (i + 1 - k >= 1 && i + 1 - k <= 4) ? C[d[i]][i + 1 - k] : 0;
    int S0[7], S1[7], S2[7];
    S0[0] = S1[0] = S2[0] = 0;
    for (int i = 0; i < 6; i++) { S0[i + 1] = S0[i] + T[i][0]; S1[i + 1] = S1[i] + T[i][1]; S2[i + 1] = S2[i] + T[i][2]; }
    for (int p = 0; p < 6; p++) for (int q = p + 1; q < 6; q++) {
        const uint32_t r = (uint32_t)(S0[p] + (S1[q] - S1[p + 1]) + (S2[6] - S2[q + 1]));
        const int pi = C[d[q]][2] + d[p];
        const uint64_t bit = 1ULL << (pi & 63);
        uint64_t *w0 = &VV[r].v[0][pi >> 6], *w1 = &VV[r].v[1][pi >> 6];
        if (which & 1) { if (on0) *w0 |= bit; else *w0 &= ~bit; }
        if (which & 2) { if (on1) *w1 |= bit; else *w1 &= ~bit; }
    }
}

static inline uint32_t rank6s(const int *d) {
    return (uint32_t)(C[d[0]][1] + C[d[1]][2] + C[d[2]][3] + C[d[3]][4] + C[d[4]][5] + C[d[5]][6]);
}

static void build_all(void) {
    memset(c5, 0, sizeof c5); memset(VV, 0, sizeof VV);
    memset(c1, 0, sizeof c1); memset(c2, 0, sizeof c2); memset(c3, 0, sizeof c3); memset(c4, 0, sizeof c4);
    c0 = 0;
    int d[6]; uint32_t r = 0;
    for (d[5] = 5; d[5] < N; d[5]++)
    for (d[4] = 4; d[4] < d[5]; d[4]++)
    for (d[3] = 3; d[3] < d[4]; d[3]++)
    for (d[2] = 2; d[2] < d[3]; d[2]++)
    for (d[1] = 1; d[1] < d[2]; d[1]++)
    for (d[0] = 0; d[0] < d[1]; d[0]++, r++) {
        uint64_t m = 0;
        for (int i = 0; i < 6; i++) m |= 1ULL << d[i];
        int c = 0;
        for (int t = 0; t < K; t++) c += (__builtin_popcountll(m & tk[t]) >= 3);
        cnt6[r] = (uint8_t)c;
        if (c == 0) { upd_uncov(d, 1); vec_upd(d, 1, 1, 0); }
        else if (c == 1) vec_upd(d, 2, 0, 1);
    }
    zone_unions();
}

/* c(Z) = #uncovered 6-sets containing Z */
static inline int64_t cZ(uint64_t Z, int sz) {
    switch (sz) {
        case 0: return c0;
        case 1: return c1[__builtin_ctzll(Z)];
        case 2: return c2[rank_mask(Z)];
        case 3: return c3[rank_mask(Z)];
        case 4: return c4[rank_mask(Z)];
        case 5: return c5[rank_mask(Z)];
        case 6: return cnt6[rank_mask(Z)] == 0;
        default: return 0;
    }
}

/* sum over S subset of Y[from..] (sizes so that |Z+S| <= 6) of (-1)^|S| c(Z+S), with zero pruning */
static int64_t ie_rec(uint64_t Z, int sz, const int *Y, int ny, int from) {
    int64_t s = 0;
    for (int i = from; i < ny; i++) {
        uint64_t Z2 = Z | (1ULL << Y[i]);
        int64_t v = cZ(Z2, sz + 1);
        if (!v) continue;
        s += v;
        if (sz + 1 < 6) s -= ie_rec(Z2, sz + 1, Y, ny, i + 1);
    }
    return s;
}

/* #uncovered D with Z subset D and D & X = 0 (Z & X = 0) */
static int64_t count_avoid(uint64_t Z, uint64_t X) {
    if (Z & X) return 0;
    int Y[N], ny = 0;
    while (X) { Y[ny++] = __builtin_ctzll(X); X &= X - 1; }
    int sz = __builtin_popcountll(Z);
    int64_t v = cZ(Z, sz);
    if (!v) return 0;
    return v - ie_rec(Z, sz, Y, ny, 0);
}

static inline int64_t Nof(uint64_t X) { return count_avoid(0, X); }

static void recompute_Nz(void) {
    for (int s = 1; s <= 8; s++) Nz[s] = Nof(U[s]);
}
static int64_t sumNz(void) { int64_t L = 0; for (int s = 1; s <= 8; s++) L += Nz[s]; return L; }

/* ---------- move delta ---------- */
static inline uint64_t oth_union(int t) {
    uint64_t o = 0;
    for (int u = 0; u < K; u++) if (u != t && zn[u] == zn[t]) o |= tk[u];
    return o;
}

/* pairs-within-Y bitmap */
static void pairs_within(uint64_t Y, uint64_t *P) {
    memset(P, 0, PW * sizeof(uint64_t));
    for (uint64_t m = Y; m; m &= m - 1) {
        int y2 = __builtin_ctzll(m);
        uint64_t row = Y & ((1ULL << y2) - 1ULL);
        if (!row) continue;
        int off = C[y2][2];
        int w = off >> 6, sh = off & 63;
        P[w] |= row << sh;
        if (sh && (row >> (64 - sh))) P[w + 1] |= row >> (64 - sh);
    }
}

/* gather entries: (V row, zone subset) for D = F3 + {o1} + pair; processed after prefetch */
typedef struct { const uint64_t *v; uint8_t zs; int8_t sign; } Ent;

static int gather(Ent *E, int ne, int V, uint64_t F3, uint64_t O, const uint64_t *Uz, int nz, int sign) {
    uint8_t zl = 0;
    for (int i = 0; i < nz; i++) if (!(Uz[i] & F3)) zl |= (uint8_t)(1u << i);
    if (!zl) return ne;
    for (uint64_t m = O; m; m &= m - 1) {
        const int o1 = __builtin_ctzll(m);
        uint8_t zs = zl;
        for (int i = 0; i < nz; i++) if ((Uz[i] >> o1) & 1ULL) zs &= (uint8_t)~(1u << i);
        if (!zs) continue;
        const uint64_t *v = VV[rank_mask(F3 | (1ULL << o1))].v[V];
        __builtin_prefetch(v); __builtin_prefetch(v + 8);
        E[ne].v = v; E[ne].zs = zs; E[ne].sign = (int8_t)sign; ne++;
    }
    return ne;
}

static int64_t move_delta(int t, int a, int b) {
    const int z = zn[t];
    const uint64_t ba = 1ULL << a, bb = 1ULL << b;
    const uint64_t R = tk[t] & ~ba;
    const uint64_t O = ALL & ~(R | ba | bb);
    uint64_t Uz[8] = {0}; int wz[8] = {0}; int nz = 0;
    uint64_t PZ[8][PW] __attribute__((aligned(64)));
    for (int s = 1; s <= 8; s++) {
        if (s == z) continue;
        int f = -1;
        for (int i = 0; i < nz; i++) if (Uz[i] == U[s]) { f = i; break; }
        if (f >= 0) { wz[f]++; continue; }
        pairs_within(O & ~U[s], PZ[nz]);
        Uz[nz] = U[s]; wz[nz] = 1; nz++;
    }
    int r[5], nr = 0;
    for (uint64_t m = R; m; m &= m - 1) r[nr++] = __builtin_ctzll(m);
    static Ent E[2 * 10 * N];
    int ne = 0;
    for (int i = 0; i < 5; i++) for (int j = i + 1; j < 5; j++) {
        const uint64_t pi = (1ULL << r[i]) | (1ULL << r[j]);
        ne = gather(E, ne, V1, pi | ba, O, Uz, nz, 1);
        ne = gather(E, ne, V0, pi | bb, O, Uz, nz, -1);
    }
    int64_t g3 = 0;
#ifdef PWF_AVX512
    __m512i P0[8], P1[8], accp[8], accn[8];
    for (int i = 0; i < nz; i++) {
        P0[i] = _mm512_load_si512((const void *)PZ[i]); P1[i] = _mm512_load_si512((const void *)(PZ[i] + 8));
        accp[i] = _mm512_setzero_si512(); accn[i] = _mm512_setzero_si512();
    }
    for (int e = 0; e < ne; e++) {
        const __m512i v0 = _mm512_load_si512((const void *)E[e].v), v1 = _mm512_load_si512((const void *)(E[e].v + 8));
        __m512i *acc = (E[e].sign > 0) ? accp : accn;
        for (unsigned zs = E[e].zs; zs; zs &= zs - 1) {
            const int i = __builtin_ctz(zs);
            acc[i] = _mm512_add_epi64(acc[i], _mm512_add_epi64(_mm512_popcnt_epi64(_mm512_and_si512(v0, P0[i])), _mm512_popcnt_epi64(_mm512_and_si512(v1, P1[i]))));
        }
    }
    for (int i = 0; i < nz; i++) g3 += (int64_t)wz[i] * ((int64_t)_mm512_reduce_add_epi64(accp[i]) - (int64_t)_mm512_reduce_add_epi64(accn[i]));
#else
    int64_t accs[8] = {0};
    for (int e = 0; e < ne; e++) {
        const uint64_t *v = E[e].v;
        for (unsigned zs = E[e].zs; zs; zs &= zs - 1) {
            const int i = __builtin_ctz(zs);
            int c = 0;
            for (int w = 0; w < 11; w++) c += __builtin_popcountll(v[w] & PZ[i][w]);
            accs[i] += E[e].sign * c;
        }
    }
    for (int i = 0; i < nz; i++) g3 += (int64_t)wz[i] * accs[i];
#endif
    int64_t g = g3 / 3;
    const uint64_t oth = oth_union(t);
    g += count_avoid(ba, oth | R | bb);
    g -= count_avoid(bb, oth | R | ba);
    return g;
}

static inline void add_c(uint64_t Z, int v) {
    switch (__builtin_popcountll(Z)) {
        case 1: c1[__builtin_ctzll(Z)] += v; break;
        case 2: c2[rank_mask(Z)] += v; break;
        case 3: c3[rank_mask(Z)] += v; break;
        case 4: c4[rank_mask(Z)] += v; break;
        case 5: c5[rank_mask(Z)] += (uint8_t)v; break;
        default: break;
    }
}

/* commit: update cnt6 and derived tables for the move, then ticket/unions/Nz.
   c-tables are updated in batch per (side, pair of R): subsets Z = Z_F + Z_O. */
static int32_t h1[N], h2[N][N];
static void move_commit(int t, int a, int b, int64_t delta) {
    const uint64_t ba = 1ULL << a, bb = 1ULL << b;
    const uint64_t R = tk[t] & ~ba;
    const uint64_t O = ALL & ~(R | ba | bb);
    int r[5], nr = 0, o[N], no = 0;
    for (uint64_t m = R; m; m &= m - 1) r[nr++] = __builtin_ctzll(m);
    for (uint64_t m = O; m; m &= m - 1) o[no++] = __builtin_ctzll(m);
    for (int side = 0; side < 2; side++) {
        const int x = side ? b : a;
        const int dl = side ? -1 : 1;
        for (int i = 0; i < 5; i++) for (int j = i + 1; j < 5; j++) {
            uint64_t fz[8]; /* subsets of F3 */
            { int f[3] = {x, r[i], r[j]}; for (int q = 0; q < 8; q++) { uint64_t m = 0; for (int k = 0; k < 3; k++) if (q >> k & 1) m |= 1ULL << f[k]; fz[q] = m; } }
            int hc = 0;
            for (int p = 0; p < no; p++) for (int q = p + 1; q < no; q++) for (int w = q + 1; w < no; w++) {
                int e[6] = {x, r[i], r[j], o[p], o[q], o[w]};
                for (int u = 1; u < 6; u++) { int v = e[u], k = u - 1; while (k >= 0 && e[k] > v) { e[k + 1] = e[k]; k--; } e[k + 1] = v; }
                uint32_t rk = rank6s(e);
                int c = cnt6[rk];
                int tr = 0;
                if (side == 0) {
                    cnt6[rk] = (uint8_t)(c - 1);
                    if (c == 1) { vec_upd(e, 3, 1, 0); tr = 1; }
                    else if (c == 2) vec_upd(e, 2, 0, 1);
                } else {
                    cnt6[rk] = (uint8_t)(c + 1);
                    if (c == 0) { vec_upd(e, 3, 0, 1); tr = 1; }
                    else if (c == 1) vec_upd(e, 2, 0, 0);
                }
                if (tr) {
                    const uint64_t O3 = (1ULL << o[p]) | (1ULL << o[q]) | (1ULL << o[w]);
                    /* Z_O = O3 with |Z_F| <= 2 */
                    for (int zq = 0; zq < 8; zq++) if (zq != 7) add_c(fz[zq] | O3, dl);
                    hc++;
                    h1[o[p]]++; h1[o[q]]++; h1[o[w]]++;
                    h2[o[p]][o[q]]++; h2[o[p]][o[w]]++; h2[o[q]][o[w]]++;
                }
            }
            if (!hc) continue;
            c0 += dl * hc;
            for (int zq = 1; zq < 8; zq++) add_c(fz[zq], dl * hc);
            for (int p = 0; p < no; p++) {
                if (h1[o[p]]) { const int v = dl * h1[o[p]]; for (int zq = 0; zq < 8; zq++) add_c(fz[zq] | (1ULL << o[p]), v); h1[o[p]] = 0; }
                for (int q = p + 1; q < no; q++) if (h2[o[p]][o[q]]) {
                    const int v = dl * h2[o[p]][o[q]];
                    const uint64_t P2 = (1ULL << o[p]) | (1ULL << o[q]);
                    for (int zq = 0; zq < 8; zq++) add_c(fz[zq] | P2, v);
                    h2[o[p]][o[q]] = 0;
                }
            }
        }
    }
    tk[t] = R | bb;
    zone_unions();
    recompute_Nz();
    loss += delta;
}

/* ---------- zone ops ---------- */
static int64_t zswap_delta(int p, int q) {
    const int z1 = zn[p], z2 = zn[q];
    uint64_t o1 = 0, o2 = 0;
    for (int u = 0; u < K; u++) {
        if (u != p && zn[u] == z1) o1 |= tk[u];
        if (u != q && zn[u] == z2) o2 |= tk[u];
    }
    return Nof(o1 | tk[q]) - Nz[z1] + Nof(o2 | tk[p]) - Nz[z2];
}
static int64_t zmove_delta(int t, int nz) {
    const int oz = zn[t];
    uint64_t oo = 0;
    for (int u = 0; u < K; u++) if (u != t && zn[u] == oz) oo |= tk[u];
    return Nof(oo) - Nz[oz] + Nof(U[nz] | tk[t]) - Nz[nz];
}
static void zone_commit(int64_t delta) { zone_unions(); recompute_Nz(); loss += delta; }

/* ---------- IO ---------- */
static int load_layout(const char *path) {
    FILE *in = fopen(path, "r");
    if (!in) { perror("open"); return -1; }
    char line[512]; int t = 0;
    while (t < K && fgets(line, sizeof line, in)) {
        if (line[0] == '#' || line[0] == '\n') continue;
        int v[7];
        if (sscanf(line, "%d %d %d %d %d %d %d", &v[0], &v[1], &v[2], &v[3], &v[4], &v[5], &v[6]) != 7) continue;
        uint64_t m = 0;
        for (int i = 0; i < 6; i++) {
            if (v[i] < 1 || v[i] > N || (m >> (v[i] - 1) & 1ULL)) { fprintf(stderr, "bad ticket %d\n", t); fclose(in); return -1; }
            m |= 1ULL << (v[i] - 1);
        }
        if (v[6] < 1 || v[6] > 8) { fprintf(stderr, "bad zone\n"); fclose(in); return -1; }
        tk[t] = m; zn[t] = v[6]; t++;
    }
    fclose(in);
    if (t != K) { fprintf(stderr, "need %d tickets, got %d\n", K, t); return -1; }
    for (int i = 0; i < K; i++) for (int j = i + 1; j < K; j++)
        if (tk[i] == tk[j] && zn[i] == zn[j]) { fprintf(stderr, "duplicate ticket\n"); return -1; }
    return 0;
}
static void write_layout(FILE *f, const uint64_t *T, const int *Z) {
    for (int t = 0; t < K; t++) {
        for (int i = 0; i < N; i++) if ((T[t] >> i) & 1ULL) fprintf(f, "%d ", i + 1);
        fprintf(f, "%d\n", Z[t]);
    }
}
static int dup_with(uint64_t m, int z, int s1, int s2) {
    for (int u = 0; u < K; u++) if (u != s1 && u != s2 && tk[u] == m && zn[u] == z) return 1;
    return 0;
}
static int zone_count(int z) { int c = 0; for (int u = 0; u < K; u++) c += zn[u] == z; return c; }

static void random_move(int *pt, int *pa, int *pb) {
    int t = below(K), a, b;
    do a = below(N); while (!((tk[t] >> a) & 1ULL));
    do b = below(N); while ((tk[t] >> b) & 1ULL);
    *pt = t; *pa = a; *pb = b;
}

static void init_layout(void) {
    build_all();
    recompute_Nz();
    loss = sumNz();
}

/* ---------- search ---------- */
static uint64_t bt[MAXK]; static int bz[MAXK]; static int64_t best;
static const char *outp;
static long long ev;
static void save_best(void) {
    best = loss; memcpy(bt, tk, sizeof tk); memcpy(bz, zn, sizeof zn);
    char tmp[1024]; snprintf(tmp, sizeof tmp, "%s.tmp", outp);
    FILE *f = fopen(tmp, "w"); if (!f) return;
    write_layout(f, bt, bz);
    fprintf(f, "# loss %lld ev %lld cpu %.2f\n", (long long)best, ev, cpu());
    fclose(f); rename(tmp, outp);
}
static void restore_best(void) { memcpy(tk, bt, sizeof tk); memcpy(zn, bz, sizeof zn); init_layout(); }

static void kick(int n) {
    for (int s = 0; s < n; s++) {
        int t, a, b; random_move(&t, &a, &b);
        uint64_t nt = (tk[t] & ~(1ULL << a)) | (1ULL << b);
        if (dup_with(nt, zn[t], t, -1)) continue;
        int64_t d = move_delta(t, a, b); ev++;
        move_commit(t, a, b, d);
    }
}

/* full 1-move neighbourhood scan; returns best delta and fills move; kind 0 number, 1 zmove, 2 zswap */
static int64_t scan_best(int *kind, int *x1, int *x2, int *x3, int allow_zone_move, long long *nev) {
    int64_t bd = INT64_MAX;
    for (int t = 0; t < K; t++)
        for (int a = 0; a < N; a++) if ((tk[t] >> a) & 1ULL)
            for (int b = 0; b < N; b++) if (!((tk[t] >> b) & 1ULL)) {
                uint64_t nt = (tk[t] & ~(1ULL << a)) | (1ULL << b);
                if (dup_with(nt, zn[t], t, -1)) continue;
                int64_t d = move_delta(t, a, b); (*nev)++;
                if (d < bd) { bd = d; *kind = 0; *x1 = t; *x2 = a; *x3 = b; }
            }
    for (int p = 0; p < K; p++) for (int q = p + 1; q < K; q++) {
        if (zn[p] == zn[q] || dup_with(tk[p], zn[q], p, q) || dup_with(tk[q], zn[p], p, q)) continue;
        int64_t d = zswap_delta(p, q); (*nev)++;
        if (d < bd) { bd = d; *kind = 2; *x1 = p; *x2 = q; }
    }
    if (allow_zone_move) for (int t = 0; t < K; t++) for (int z = 1; z <= 8; z++) {
        if (z == zn[t] || zone_count(zn[t]) < 2 || dup_with(tk[t], z, t, -1)) continue;
        int64_t d = zmove_delta(t, z); (*nev)++;
        if (d < bd) { bd = d; *kind = 1; *x1 = t; *x2 = z; }
    }
    return bd;
}

int main(int argc, char **argv) {
    for (int n = 0; n <= N; n++) for (int k = 0; k < 8; k++)
        C[n][k] = (k == 0) ? 1 : (n == 0 ? 0 : C[n - 1][k - 1] + C[n - 1][k]);
    if (argc < 4) {
        fprintf(stderr, "usage: verify K file | selftest K file n seed | bench K file secs | local K file | tabu K start budget seed out fixed|free [stall]\n");
        return 2;
    }
    K = atoi(argv[2]);
    if (K < 1 || K > MAXK || load_layout(argv[3])) return 2;
    if (!strcmp(argv[1], "verify")) { printf("%lld\n", (long long)direct_full()); return 0; }
    init_layout();
    if (!strcmp(argv[1], "selftest")) {
        int n = atoi(argv[4]); rs ^= strtoull(argv[5], NULL, 10) * 0x9E3779B97F4A7C15ULL; if (!rs) rs = 1;
        int64_t L0 = direct_full();
        int bad = 0, nm = 0, nzs = 0, nzm = 0, ncom = 0;
        if (L0 != loss) { printf("INIT_MISMATCH direct=%lld fast=%lld\n", (long long)L0, (long long)loss); return 3; }
        for (int it = 0; it < n; it++) {
            int kind = below(10);
            uint64_t st[MAXK]; int sz[MAXK]; memcpy(st, tk, sizeof tk); memcpy(sz, zn, sizeof zn);
            int64_t d; int ok = 1;
            if (kind == 0) {
                int p = below(K), q = below(K);
                if (zn[p] == zn[q] || dup_with(tk[p], zn[q], p, q) || dup_with(tk[q], zn[p], p, q)) { it--; continue; }
                d = zswap_delta(p, q); int z = zn[p]; zn[p] = zn[q]; zn[q] = z; nzs++;
            } else if (kind == 1) {
                int t = below(K), z = 1 + below(8);
                if (z == zn[t] || dup_with(tk[t], z, t, -1)) { it--; continue; }
                d = zmove_delta(t, z); zn[t] = z; nzm++;
            } else {
                int t, a, b; random_move(&t, &a, &b);
                uint64_t nt = (tk[t] & ~(1ULL << a)) | (1ULL << b);
                if (dup_with(nt, zn[t], t, -1)) { it--; continue; }
                d = move_delta(t, a, b); tk[t] = nt; nm++;
                /* commit for real half of the time via fast path to test maintenance */
                if (below(2)) {
                    tk[t] = st[t]; move_commit(t, a, b, d); ncom++;
                    int64_t full = direct_full();
                    if (full != L0 + d || loss != full || sumNz() != full) { ok = 0; printf("COMMIT_MISMATCH it=%d full=%lld exp=%lld loss=%lld sumNz=%lld\n", it, (long long)full, (long long)(L0 + d), (long long)loss, (long long)sumNz()); }
                    L0 = full; if (!ok) bad++;
                    continue;
                }
            }
            int64_t full = direct_full();
            if (full != L0 + d) { ok = 0; printf("DELTA_MISMATCH it=%d kind=%d full=%lld exp=%lld\n", it, kind, (long long)full, (long long)(L0 + d)); }
            if (!ok) bad++;
            memcpy(tk, st, sizeof tk); memcpy(zn, sz, sizeof zn); zone_unions();
            if (kind <= 1) recompute_Nz();
        }
        printf("{\"selftest\":%d,\"number_moves\":%d,\"commits\":%d,\"zone_swaps\":%d,\"zone_moves\":%d,\"mismatches\":%d,\"final_loss\":%lld}\n", n, nm, ncom, nzs, nzm, bad, (long long)loss);
        return bad ? 3 : 0;
    }
    if (!strcmp(argv[1], "bench")) {
        double secs = atof(argv[4]);
        double t0 = cpu(); long long n = 0; int64_t s = 0;
        while (cpu() - t0 < secs) for (int r = 0; r < 200; r++) {
            int t, a, b; random_move(&t, &a, &b); s += move_delta(t, a, b); n++;
        }
        double te = (cpu() - t0) / n;
        t0 = cpu(); long long m = 0;
        while (cpu() - t0 < secs) for (int r = 0; r < 5; r++) {
            int t, a, b; random_move(&t, &a, &b);
            int64_t d = move_delta(t, a, b); move_commit(t, a, b, d);
            int64_t d2 = move_delta(t, b, a); move_commit(t, b, a, d2); m += 2;
        }
        double tc = (cpu() - t0) / m;
        t0 = cpu(); long long zz = 0;
        while (cpu() - t0 < secs) { int p = below(K), q = below(K); if (zn[p] != zn[q]) { s += zswap_delta(p, q); zz++; } }
        double tz = (cpu() - t0) / zz;
        printf("{\"K\":%d,\"loss\":%lld,\"eval_us\":%.2f,\"evals_per_s\":%.0f,\"commit_us\":%.1f,\"zswap_eval_us\":%.2f,\"chk\":%lld}\n",
               K, (long long)loss, te * 1e6, 1.0 / te, tc * 1e6, tz * 1e6, (long long)s);
        return 0;
    }
    if (!strcmp(argv[1], "local")) {
        int kind = -1, x1 = 0, x2 = 0, x3 = 0; long long nev = 0;
        double t0 = cpu();
        int64_t bd = scan_best(&kind, &x1, &x2, &x3, 1, &nev);
        printf("{\"K\":%d,\"loss\":%lld,\"direct\":%lld,\"neighbours\":%lld,\"best_delta\":%lld,\"kind\":%d,\"cpu\":%.2f}\n",
               K, (long long)loss, (long long)direct_full(), nev, (long long)bd, kind, cpu() - t0);
        return 0;
    }
    if (!strcmp(argv[1], "tabu")) {
        if (argc < 8) return 2;
        double bud = atof(argv[4]);
        uint64_t seed = strtoull(argv[5], NULL, 10);
        rs = 0x9E3779B97F4A7C15ULL ^ (seed * 0xBF58476D1CE4E5B9ULL + 0x94D049BB133111EBULL); if (!rs) rs = 1;
        outp = argv[6];
        const int azm = !strcmp(argv[7], "free");
        const int stall_lim = (argc > 8) ? atoi(argv[8]) : 250;
        static int tin[MAXK][N], tzn[MAXK][9];
        memset(tin, 0, sizeof tin); memset(tzn, 0, sizeof tzn);
        const int64_t start = loss;
        save_best();
        long long it = 0, last_imp = 0, restarts = 0, checks = 0; int mism = 0;
        double scan_cpu = 0, commit_cpu = 0;
        while (cpu() < bud) {
            it++;
            int64_t bd = INT64_MAX; int kind = -1, x1 = 0, x2 = 0, x3 = 0, ties = 0;
            double c0t = cpu();
            for (int t = 0; t < K; t++)
                for (int a = 0; a < N; a++) if ((tk[t] >> a) & 1ULL)
                    for (int b = 0; b < N; b++) if (!((tk[t] >> b) & 1ULL)) {
                        uint64_t nt = (tk[t] & ~(1ULL << a)) | (1ULL << b);
                        if (dup_with(nt, zn[t], t, -1)) continue;
                        int64_t d = move_delta(t, a, b); ev++;
                        if (tin[t][b] > it && loss + d >= best) continue;
                        if (d < bd) { bd = d; kind = 0; x1 = t; x2 = a; x3 = b; ties = 1; }
                        else if (d == bd && below(++ties) == 0) { kind = 0; x1 = t; x2 = a; x3 = b; }
                    }
            for (int p = 0; p < K; p++) for (int q = p + 1; q < K; q++) {
                if (zn[p] == zn[q] || dup_with(tk[p], zn[q], p, q) || dup_with(tk[q], zn[p], p, q)) continue;
                int64_t d = zswap_delta(p, q); ev++;
                if ((tzn[p][zn[q]] > it || tzn[q][zn[p]] > it) && loss + d >= best) continue;
                if (d < bd) { bd = d; kind = 2; x1 = p; x2 = q; ties = 1; }
                else if (d == bd && below(++ties) == 0) { kind = 2; x1 = p; x2 = q; }
            }
            if (azm) for (int t = 0; t < K; t++) for (int z = 1; z <= 8; z++) {
                if (z == zn[t] || zone_count(zn[t]) < 2 || dup_with(tk[t], z, t, -1)) continue;
                int64_t d = zmove_delta(t, z); ev++;
                if (tzn[t][z] > it && loss + d >= best) continue;
                if (d < bd) { bd = d; kind = 1; x1 = t; x2 = z; ties = 1; }
                else if (d == bd && below(++ties) == 0) { kind = 1; x1 = t; x2 = z; }
            }
            double c1t = cpu(); scan_cpu += c1t - c0t;
            if (kind < 0) break;
            const int ten = 7 + below(14);
            if (kind == 0) { tin[x1][x2] = (int)(it + ten); move_commit(x1, x2, x3, bd); }
            else if (kind == 1) { tzn[x1][zn[x1]] = (int)(it + ten); zn[x1] = x2; zone_commit(bd); }
            else { tzn[x1][zn[x1]] = (int)(it + ten); tzn[x2][zn[x2]] = (int)(it + ten); int z = zn[x1]; zn[x1] = zn[x2]; zn[x2] = z; zone_commit(bd); }
            commit_cpu += cpu() - c1t;
            if (loss < best) { save_best(); last_imp = it; fprintf(stderr, "it %lld best %lld cpu %.1f\n", it, (long long)best, cpu()); }
            if (it - last_imp >= stall_lim) {
                int64_t chk = direct_full(); checks++;
                if (chk != loss) { mism++; fprintf(stderr, "MISMATCH it %lld chk=%lld loss=%lld\n", it, (long long)chk, (long long)loss); return 3; }
                restore_best(); kick(4 + below(5));
                memset(tin, 0, sizeof tin); memset(tzn, 0, sizeof tzn);
                restarts++; last_imp = it;
                fprintf(stderr, "restart %lld it %lld loss %lld best %lld ev %lld cpu %.1f\n", restarts, it, (long long)loss, (long long)best, ev, cpu());
            }
        }
        int64_t chk = direct_full(); checks++;
        if (chk != loss) { fprintf(stderr, "MISMATCH end\n"); return 3; }
        memcpy(tk, bt, sizeof tk); memcpy(zn, bz, sizeof zn);
        int64_t fin = direct_full();
        if (fin != best) { fprintf(stderr, "FINAL_MISMATCH\n"); return 3; }
        loss = fin; save_best();
        printf("{\"K\":%d,\"seed\":%llu,\"zone_mode\":\"%s\",\"start_loss\":%lld,\"best_loss\":%lld,\"final_full_loss\":%lld,\"evaluations\":%lld,\"iterations\":%lld,\"restarts\":%lld,\"cpu_seconds\":%.2f,\"scan_cpu\":%.1f,\"commit_cpu\":%.1f,\"evals_per_cpu_s\":%.0f,\"direct_checks\":%lld,\"recheck_mismatches\":%d}\n",
               K, (unsigned long long)seed, argv[7], (long long)start, (long long)best, (long long)fin, ev, it, restarts, cpu(), scan_cpu, commit_cpu, ev / cpu(), checks, mism);
        return 0;
    }
    return 2;
}

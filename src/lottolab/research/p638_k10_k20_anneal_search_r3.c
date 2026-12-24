/*
 * Exact simulated annealing helper for Power Lotto layouts (any prize, R3).
 *
 * A ticket wins on a draw (6 distinct numbers in 1..38 and zone in 1..8) if
 * it matches >= 3 main numbers, or matches >= 1 main number and the zone.
 *
 *   loss = sum over all 6-sets d of [no ticket has |T & d| >= 3]
 *          * #{zones s in 1..8 : d misses every ticket in zone s}.
 *
 * Subcommands:
 *   verify K layout_file
 *       Validate K unique legal tickets (lines: n1 n2 n3 n4 n5 n6 zone),
 *       compute exact loss from scratch, and print the integer loss.
 *
 *   search K start_file budget_cpu_sec seed out_file zone_mode
 *       zone_mode: "fixed" (only zone swaps preserving histogram) or
 *                  "free"  (zone swaps and zone moves keeping active zones >= 1).
 *       Saves every improvement atomically to out_file.
 *       Recomputes exact full loss at the end of every round and exits 3 on
 *       any mismatch. Prints a single JSON summary line on stdout.
 */

#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <time.h>
#include <unistd.h>

#define N 38
#define H 19
#define DR 2760681
#define MAX_K 24
#define OUTCOMES 22085448LL

static uint32_t lo[1u << H], hi[1u << H];
static uint64_t dm[DR];
static uint8_t cov[DR], A[DR];

static int K;
static int zn[MAX_K];
static uint64_t tk[MAX_K];
static long long loss;
static uint64_t rs;

static uint64_t bt[MAX_K];
static int bz[MAX_K];
static long long best;
static int best_dirty;
static const char *best_tag = "start";
static double last_save_cpu;
static int save_seq;
static const char *op;
static long long ev;
static int round_mismatches;
static uint64_t run_seed;
static const char *run_zone_mode;

static inline uint64_t rnd(void) {
    rs ^= rs << 13;
    rs ^= rs >> 7;
    rs ^= rs << 17;
    return rs;
}

static inline int below(int n) {
    return (int)(rnd() % (uint64_t)n);
}

static inline double unit(void) {
    return (double)(rnd() >> 11) * (1.0 / 9007199254740992.0);
}

static double cpu(void) {
    struct rusage u;
    getrusage(RUSAGE_SELF, &u);
    return (double)u.ru_utime.tv_sec + 1e-6 * (double)u.ru_utime.tv_usec;
}

static inline uint32_t ix(uint64_t m) {
    return lo[m & ((1u << H) - 1u)] + hi[m >> H];
}

static void init_tables(void) {
    uint32_t c[20][8];
    for (int i = 0; i < 20; i++) {
        for (int j = 0; j < 8; j++) {
            c[i][j] = (j == 0) ? 1u : ((i == 0) ? 0u : c[i - 1][j - 1] + c[i - 1][j]);
        }
    }
    uint32_t st = 0;
    uint32_t rk[8] = {0};
    uint32_t start[8];
    for (int p = 0; p <= 6; p++) {
        start[p] = st;
        st += c[H][p] * c[H][6 - p];
    }
    for (uint32_t m = 0; m < (1u << H); m++) {
        int p = __builtin_popcount(m);
        if (p > 6) continue;
        lo[m] = start[p] + rk[p] * c[H][6 - p];
        hi[m] = rk[p];
        rk[p]++;
    }
    static uint32_t byp[7][100000];
    int n[7] = {0};
    for (uint32_t m = 0; m < (1u << H); m++) {
        int p = __builtin_popcount(m);
        if (p <= 6) byp[p][n[p]++] = m;
    }
    for (int p = 0; p <= 6; p++) {
        for (int i = 0; i < n[p]; i++) {
            for (int j = 0; j < n[6 - p]; j++) {
                uint64_t d = (uint64_t)byp[p][i] | ((uint64_t)byp[6 - p][j] << H);
                dm[ix(d)] = d;
            }
        }
    }
}

static long long full_eval(void) {
    uint64_t U[9] = {0};
    for (int t = 0; t < K; t++) U[zn[t]] |= tk[t];
    long long L = 0;
    for (int i = 0; i < DR; i++) {
        uint64_t d = dm[i];
        int c = 0;
        for (int t = 0; t < K; t++) {
            c += (__builtin_popcountll(d & tk[t]) >= 3);
        }
        cov[i] = (uint8_t)c;
        int a = !(d & U[1]) + !(d & U[2]) + !(d & U[3]) + !(d & U[4]) +
                !(d & U[5]) + !(d & U[6]) + !(d & U[7]) + !(d & U[8]);
        A[i] = (uint8_t)a;
        if (!c) L += a;
    }
    return L;
}

static int has_duplicate(uint64_t mask, int zone, int skip1, int skip2) {
    for (int u = 0; u < K; u++) {
        if (u == skip1 || u == skip2) continue;
        if (tk[u] == mask && zn[u] == zone) return 1;
    }
    return 0;
}

static int zone_count(int zone) {
    int cnt = 0;
    for (int u = 0; u < K; u++) {
        if (zn[u] == zone) cnt++;
    }
    return cnt;
}

/* Evaluate moving ticket t: number a -> number b (read-only). */
static long long mv_eval(int t, int a, int b) {
    const uint64_t ba = 1ULL << a;
    const uint64_t bb = 1ULL << b;
    const uint64_t R = tk[t] & ~ba;
    const uint64_t out = ((1ULL << N) - 1ULL) & ~(R | ba | bb);
    int r[5], n = 0, o[31], m = 0;
    for (int i = 0; i < N; i++) {
        if ((R >> i) & 1ULL) r[n++] = i;
        if ((out >> i) & 1ULL) o[m++] = i;
    }
    uint64_t oth = 0;
    for (int u = 0; u < K; u++) {
        if (u != t && zn[u] == zn[t]) oth |= tk[u];
    }
    long long g = 0;
    for (int i = 0; i < 5; i++) {
        for (int j = i + 1; j < 5; j++) {
            const uint64_t p = (1ULL << r[i]) | (1ULL << r[j]);
            for (int x = 0; x < m; x++) {
                const uint64_t px = p | (1ULL << o[x]);
                for (int y = x + 1; y < m; y++) {
                    const uint64_t q = px | (1ULL << o[y]);
                    for (int z = y + 1; z < m; z++) {
                        const uint64_t w = q | (1ULL << o[z]);
                        const uint32_t ia = ix(w | ba);
                        const uint32_t ib = ix(w | bb);
                        g += (cov[ia] == 1) ? A[ia] : 0;
                        g -= (cov[ib] == 0) ? A[ib] : 0;
                    }
                }
            }
        }
    }
    const int da = !(oth & ba);
    const int db = !(oth & bb);
    if (da || db) {
        int f[31], k = 0;
        for (int i = 0; i < m; i++) {
            if (!((oth >> o[i]) & 1ULL)) f[k++] = o[i];
        }
        if (da && db) {
            for (int v = 0; v < k; v++) {
                const uint64_t q1 = 1ULL << f[v];
                for (int w = v + 1; w < k; w++) {
                    const uint64_t q2 = q1 | (1ULL << f[w]);
                    for (int x = w + 1; x < k; x++) {
                        const uint64_t q3 = q2 | (1ULL << f[x]);
                        for (int y = x + 1; y < k; y++) {
                            const uint64_t q4 = q3 | (1ULL << f[y]);
                            for (int z = y + 1; z < k; z++) {
                                const uint64_t e = q4 | (1ULL << f[z]);
                                g += (cov[ix(e | ba)] == 0);
                                g -= (cov[ix(e | bb)] == 0);
                            }
                        }
                    }
                }
            }
        } else if (da) {
            for (int v = 0; v < k; v++) {
                const uint64_t q1 = 1ULL << f[v];
                for (int w = v + 1; w < k; w++) {
                    const uint64_t q2 = q1 | (1ULL << f[w]);
                    for (int x = w + 1; x < k; x++) {
                        const uint64_t q3 = q2 | (1ULL << f[x]);
                        for (int y = x + 1; y < k; y++) {
                            const uint64_t q4 = q3 | (1ULL << f[y]);
                            for (int z = y + 1; z < k; z++) {
                                const uint64_t e = q4 | (1ULL << f[z]);
                                g += (cov[ix(e | ba)] == 0);
                            }
                        }
                    }
                }
            }
        } else {
            for (int v = 0; v < k; v++) {
                const uint64_t q1 = 1ULL << f[v];
                for (int w = v + 1; w < k; w++) {
                    const uint64_t q2 = q1 | (1ULL << f[w]);
                    for (int x = w + 1; x < k; x++) {
                        const uint64_t q3 = q2 | (1ULL << f[x]);
                        for (int y = x + 1; y < k; y++) {
                            const uint64_t q4 = q3 | (1ULL << f[y]);
                            for (int z = y + 1; z < k; z++) {
                                const uint64_t e = q4 | (1ULL << f[z]);
                                g -= (cov[ix(e | bb)] == 0);
                            }
                        }
                    }
                }
            }
        }
    }
    return g;
}

/* Commit moving ticket t: number a -> number b (updates cov, A, tk, loss). */
static long long mv_commit(int t, int a, int b) {
    const uint64_t ba = 1ULL << a;
    const uint64_t bb = 1ULL << b;
    const uint64_t R = tk[t] & ~ba;
    const uint64_t out = ((1ULL << N) - 1ULL) & ~(R | ba | bb);
    int r[5], n = 0, o[31], m = 0;
    for (int i = 0; i < N; i++) {
        if ((R >> i) & 1ULL) r[n++] = i;
        if ((out >> i) & 1ULL) o[m++] = i;
    }
    uint64_t oth = 0;
    for (int u = 0; u < K; u++) {
        if (u != t && zn[u] == zn[t]) oth |= tk[u];
    }
    long long g = 0;
    for (int i = 0; i < 5; i++) {
        for (int j = i + 1; j < 5; j++) {
            const uint64_t p = (1ULL << r[i]) | (1ULL << r[j]);
            for (int x = 0; x < m; x++) {
                const uint64_t px = p | (1ULL << o[x]);
                for (int y = x + 1; y < m; y++) {
                    const uint64_t q = px | (1ULL << o[y]);
                    for (int z = y + 1; z < m; z++) {
                        const uint64_t w = q | (1ULL << o[z]);
                        const uint32_t ia = ix(w | ba);
                        const uint32_t ib = ix(w | bb);
                        if (--cov[ia] == 0) g += A[ia];
                        if (cov[ib]++ == 0) g -= A[ib];
                    }
                }
            }
        }
    }
    const int da = !(oth & ba);
    const int db = !(oth & bb);
    if (da || db) {
        int f[31], k = 0;
        for (int i = 0; i < m; i++) {
            if (!((oth >> o[i]) & 1ULL)) f[k++] = o[i];
        }
        if (da && db) {
            for (int v = 0; v < k; v++) {
                const uint64_t q1 = 1ULL << f[v];
                for (int w = v + 1; w < k; w++) {
                    const uint64_t q2 = q1 | (1ULL << f[w]);
                    for (int x = w + 1; x < k; x++) {
                        const uint64_t q3 = q2 | (1ULL << f[x]);
                        for (int y = x + 1; y < k; y++) {
                            const uint64_t q4 = q3 | (1ULL << f[y]);
                            for (int z = y + 1; z < k; z++) {
                                const uint64_t e = q4 | (1ULL << f[z]);
                                const uint32_t ia = ix(e | ba);
                                const uint32_t ib = ix(e | bb);
                                g += (cov[ia] == 0);
                                A[ia]++;
                                g -= (cov[ib] == 0);
                                A[ib]--;
                            }
                        }
                    }
                }
            }
        } else if (da) {
            for (int v = 0; v < k; v++) {
                const uint64_t q1 = 1ULL << f[v];
                for (int w = v + 1; w < k; w++) {
                    const uint64_t q2 = q1 | (1ULL << f[w]);
                    for (int x = w + 1; x < k; x++) {
                        const uint64_t q3 = q2 | (1ULL << f[x]);
                        for (int y = x + 1; y < k; y++) {
                            const uint64_t q4 = q3 | (1ULL << f[y]);
                            for (int z = y + 1; z < k; z++) {
                                const uint64_t e = q4 | (1ULL << f[z]);
                                const uint32_t ia = ix(e | ba);
                                g += (cov[ia] == 0);
                                A[ia]++;
                            }
                        }
                    }
                }
            }
        } else {
            for (int v = 0; v < k; v++) {
                const uint64_t q1 = 1ULL << f[v];
                for (int w = v + 1; w < k; w++) {
                    const uint64_t q2 = q1 | (1ULL << f[w]);
                    for (int x = w + 1; x < k; x++) {
                        const uint64_t q3 = q2 | (1ULL << f[x]);
                        for (int y = x + 1; y < k; y++) {
                            const uint64_t q4 = q3 | (1ULL << f[y]);
                            for (int z = y + 1; z < k; z++) {
                                const uint64_t e = q4 | (1ULL << f[z]);
                                const uint32_t ib = ix(e | bb);
                                g -= (cov[ib] == 0);
                                A[ib]--;
                            }
                        }
                    }
                }
            }
        }
    }
    tk[t] = R | bb;
    loss += g;
    return g;
}

/* Exact delta of swapping zones of tickets p and q (z1 != z2). */
static long long zone_swap_op(int p, int q, int commit) {
    const int z1 = zn[p], z2 = zn[q];
    const uint64_t tp = tk[p], tq = tk[q];
    uint64_t o1 = 0, o2 = 0;
    for (int u = 0; u < K; u++) {
        if (u != p && zn[u] == z1) o1 |= tk[u];
        if (u != q && zn[u] == z2) o2 |= tk[u];
    }
    const uint64_t b1 = o1 | tp;
    const uint64_t a1 = o1 | tq;
    const uint64_t b2 = o2 | tq;
    const uint64_t a2 = o2 | tp;
    long long g = 0;
    if (commit) {
        for (int i = 0; i < DR; i++) {
            const uint64_t d = dm[i];
            const int dA = (!(d & a1) - !(d & b1)) + (!(d & a2) - !(d & b2));
            if (dA) {
                A[i] = (uint8_t)((int)A[i] + dA);
                if (!cov[i]) g += dA;
            }
        }
        zn[p] = z2;
        zn[q] = z1;
        loss += g;
    } else {
        for (int i = 0; i < DR; i++) {
            if (cov[i]) continue;
            const uint64_t d = dm[i];
            g += (!(d & a1) - !(d & b1)) + (!(d & a2) - !(d & b2));
        }
    }
    return g;
}

/* Exact delta of moving ticket t from zn[t] to new_z (zn[t] != new_z). */
static long long zone_move_op(int t, int new_z, int commit) {
    const int old_z = zn[t];
    const uint64_t tt = tk[t];
    uint64_t oo = 0, on = 0;
    for (int u = 0; u < K; u++) {
        if (u == t) continue;
        if (zn[u] == old_z) oo |= tk[u];
        else if (zn[u] == new_z) on |= tk[u];
    }
    long long g = 0;
    if (commit) {
        for (int i = 0; i < DR; i++) {
            const uint64_t d = dm[i];
            if (!(d & tt)) continue;
            const int dA = !(d & oo) - !(d & on);
            if (dA) {
                A[i] = (uint8_t)((int)A[i] + dA);
                if (!cov[i]) g += dA;
            }
        }
        zn[t] = new_z;
        loss += g;
    } else {
        for (int i = 0; i < DR; i++) {
            if (cov[i]) continue;
            const uint64_t d = dm[i];
            if (!(d & tt)) continue;
            g += !(d & oo) - !(d & on);
        }
    }
    return g;
}

static void sleep_ms(int ms) {
    struct timespec ts;
    ts.tv_sec = ms / 1000;
    ts.tv_nsec = (long)(ms % 1000) * 1000000L;
    nanosleep(&ts, NULL);
}

static int is_transient_fs_err(int err) {
    return err == EPERM || err == EACCES || err == EBUSY || err == EAGAIN;
}

static void print_tickets_json(void) {
    printf("[");
    for (int t = 0; t < K; t++) {
        if (t > 0) printf(",");
        printf("[[");
        int first = 1;
        for (int i = 0; i < N; i++) {
            if ((bt[t] >> i) & 1ULL) {
                if (!first) printf(",");
                printf("%d", i + 1);
                first = 0;
            }
        }
        printf("],%d]", bz[t]);
    }
    printf("]");
}

static int flush_best(int force) {
    if (!best_dirty && !force) return 0;
    double now = cpu();
    if (!force && now - last_save_cpu < 2.0) return 0;

    if (strcmp(op, "-") == 0) {
        printf(
            "{\"event\":\"improvement\",\"loss\":%lld,\"ev\":%lld,\"cpu\":%.2f,"
            "\"seed\":%llu,\"zone_mode\":\"%s\",\"tag\":\"%s\",\"tickets\":",
            best,
            ev,
            now,
            (unsigned long long)run_seed,
            run_zone_mode,
            best_tag
        );
        print_tickets_json();
        printf("}\n");
        fflush(stdout);
        best_dirty = 0;
        last_save_cpu = now;
        return 0;
    }

    size_t len = strlen(op) + 32;
    char *tmp = (char *)malloc(len);
    if (!tmp) {
        fprintf(stderr, "OOM allocating temp filename\n");
        return -1;
    }
    int max_tries = force ? 20 : 3;
    int ok = 0;
    for (int attempt = 0; attempt < max_tries; attempt++) {
        snprintf(tmp, len, "%s.%d.tmp", op, ++save_seq);
        FILE *q = fopen(tmp, "w");
        if (!q) {
            int err = errno;
            if (is_transient_fs_err(err) && attempt + 1 < max_tries) {
                sleep_ms(force ? 50 * (attempt < 5 ? attempt + 1 : 5) : 20);
                continue;
            }
            fprintf(stderr, "fopen tmp failed: %s\n", strerror(err));
            break;
        }
        for (int t = 0; t < K; t++) {
            for (int i = 0; i < N; i++) {
                if ((bt[t] >> i) & 1ULL) fprintf(q, "%d ", i + 1);
            }
            fprintf(q, "%d\n", bz[t]);
        }
        fprintf(
            q,
            "# loss %lld ev %lld cpu %.2f seed %llu zone_mode %s tag %s\n",
            best,
            ev,
            cpu(),
            (unsigned long long)run_seed,
            run_zone_mode,
            best_tag
        );
        if (ferror(q) || fclose(q) != 0) {
            int err = errno;
            unlink(tmp);
            if (is_transient_fs_err(err) && attempt + 1 < max_tries) {
                sleep_ms(force ? 50 * (attempt < 5 ? attempt + 1 : 5) : 20);
                continue;
            }
            fprintf(stderr, "write tmp failed: %s\n", strerror(err));
            break;
        }
        int renamed = 0;
        for (int ra = 0; ra < (force ? 20 : 3); ra++) {
            if (rename(tmp, op) == 0) {
                renamed = 1;
                break;
            }
            int err = errno;
            if (!is_transient_fs_err(err) || ra + 1 >= (force ? 20 : 3)) {
                fprintf(stderr, "rename tmp failed: %s\n", strerror(err));
                break;
            }
            sleep_ms(force ? 50 * (ra < 5 ? ra + 1 : 5) : 20);
        }
        if (renamed) {
            ok = 1;
            best_dirty = 0;
            last_save_cpu = cpu();
            break;
        }
        unlink(tmp);
        if (!force) break;
    }
    free(tmp);
    return ok ? 0 : -1;
}

static void save_best(const char *tag) {
    best = loss;
    memcpy(bt, tk, sizeof tk);
    memcpy(bz, zn, sizeof zn);
    best_tag = tag;
    best_dirty = 1;
    (void)flush_best(0);
}

static int load_layout(const char *path) {
    FILE *in = fopen(path, "r");
    if (!in) {
        perror("fopen layout");
        return -1;
    }
    for (int t = 0; t < K; t++) {
        tk[t] = 0;
        for (int i = 0; i < 6; i++) {
            int x;
            if (fscanf(in, "%d", &x) != 1 || x < 1 || x > N) {
                fprintf(stderr, "invalid main number at ticket %d slot %d\n", t, i);
                fclose(in);
                return -1;
            }
            uint64_t bit = 1ULL << (x - 1);
            if (tk[t] & bit) {
                fprintf(stderr, "duplicate main number %d in ticket %d\n", x, t);
                fclose(in);
                return -1;
            }
            tk[t] |= bit;
        }
        int z;
        if (fscanf(in, "%d", &z) != 1 || z < 1 || z > 8) {
            fprintf(stderr, "invalid zone at ticket %d\n", t);
            fclose(in);
            return -1;
        }
        zn[t] = z;
    }
    fclose(in);
    for (int i = 0; i < K; i++) {
        for (int j = i + 1; j < K; j++) {
            if (tk[i] == tk[j] && zn[i] == zn[j]) {
                fprintf(stderr, "duplicate tickets %d and %d\n", i, j);
                return -1;
            }
        }
    }
    return 0;
}

static double base_temp_for_k(int k) {
    switch (k) {
        case 10: return 2500.0;
        case 11: return 2000.0;
        case 12: return 1600.0;
        case 13: return 1200.0;
        case 14: return 900.0;
        case 15: return 650.0;
        case 16: return 450.0;
        case 17: return 350.0;
        case 18: return 250.0;
        case 19: return 180.0;
        case 20: return 130.0;
        default: return (k < 10) ? 2800.0 : 100.0;
    }
}

static void random_kick(int kicks) {
    for (int step = 0; step < kicks; step++) {
        int t = below(K), a, b;
        do a = below(N); while (!((tk[t] >> a) & 1ULL));
        do b = below(N); while ((tk[t] >> b) & 1ULL);
        int u = -1;
        for (int i = 0, s = below(K); i < K; i++) {
            int w = (s + i) % K;
            if (w != t && ((tk[w] >> b) & 1ULL) && !((tk[w] >> a) & 1ULL)) {
                u = w;
                break;
            }
        }
        if (u >= 0) {
            uint64_t nt = (tk[t] & ~(1ULL << a)) | (1ULL << b);
            uint64_t nu = (tk[u] & ~(1ULL << b)) | (1ULL << a);
            if (!(nt == nu && zn[t] == zn[u]) &&
                !(nt == tk[u] && zn[t] == zn[u]) &&
                !has_duplicate(nt, zn[t], t, u) &&
                !has_duplicate(nu, zn[u], t, u)) {
                mv_commit(t, a, b);
                mv_commit(u, b, a);
                continue;
            }
        }
        uint64_t nt = (tk[t] & ~(1ULL << a)) | (1ULL << b);
        if (!has_duplicate(nt, zn[t], t, -1)) {
            mv_commit(t, a, b);
        }
    }
}

int main(int argc, char **argv) {
    if (argc < 2) {
        fprintf(stderr, "usage: %s verify K layout_file | search K start_file budget_cpu_sec seed out_file zone_mode\n", argv[0]);
        return 2;
    }
    if (strcmp(argv[1], "verify") == 0) {
        if (argc != 4) {
            fprintf(stderr, "usage: %s verify K layout_file\n", argv[0]);
            return 2;
        }
        K = atoi(argv[2]);
        if (K < 1 || K > MAX_K) {
            fprintf(stderr, "K must be in 1..%d\n", MAX_K);
            return 2;
        }
        init_tables();
        if (load_layout(argv[3]) != 0) return 2;
        long long L = full_eval();
        printf("%lld\n", L);
        return 0;
    }
    if (strcmp(argv[1], "search") != 0 || argc != 8) {
        fprintf(stderr, "usage: %s search K start_file budget_cpu_sec seed out_file zone_mode\n", argv[0]);
        return 2;
    }
    K = atoi(argv[2]);
    if (K < 1 || K > MAX_K) {
        fprintf(stderr, "K must be in 1..%d\n", MAX_K);
        return 2;
    }
    double bud = atof(argv[4]);
    if (bud <= 0.0) {
        fprintf(stderr, "budget_cpu_sec must be > 0\n");
        return 2;
    }
    run_seed = (uint64_t)strtoull(argv[5], NULL, 10);
    rs = 0x9E3779B97F4A7C15ULL ^ (run_seed * 0xBF58476D1CE4E5B9ULL + 0x94D049BB133111EBULL);
    if (rs == 0) rs = 0xD1B54A32D192ED03ULL;
    op = argv[6];
    run_zone_mode = argv[7];
    int allow_zone_move = 0;
    if (strcmp(run_zone_mode, "free") == 0) {
        allow_zone_move = 1;
    } else if (strcmp(run_zone_mode, "fixed") != 0) {
        fprintf(stderr, "zone_mode must be fixed or free\n");
        return 2;
    }

    init_tables();
    if (load_layout(argv[3]) != 0) return 2;

    uint64_t s0[MAX_K];
    int z0[MAX_K];
    memcpy(s0, tk, sizeof tk);
    memcpy(z0, zn, sizeof zn);

    loss = full_eval();
    long long start_loss = loss;
    best = loss + 1;
    last_save_cpu = -10.0;
    save_best("start");
    (void)flush_best(1);

    const double base_T = base_temp_for_k(K);
    const double T1 = fmax(1.0, base_T / 250.0);
    double span = bud / 6.0;
    if (span < 15.0) span = 15.0;
    if (span > bud) span = bud;

    int rd = 0;
    round_mismatches = 0;
    while (cpu() < bud) {
        int mode = rd % 4;
        double T0;
        if (mode == 0) {
            memcpy(tk, bt, sizeof tk);
            memcpy(zn, bz, sizeof zn);
            loss = full_eval();
            T0 = base_T;
        } else if (mode == 1) {
            memcpy(tk, bt, sizeof tk);
            memcpy(zn, bz, sizeof zn);
            loss = full_eval();
            T0 = 0.35 * base_T;
        } else if (mode == 2) {
            memcpy(tk, bt, sizeof tk);
            memcpy(zn, bz, sizeof zn);
            loss = full_eval();
            random_kick(3 + below(3));
            T0 = 2.0 * base_T;
        } else {
            if (rd < 4) {
                memcpy(tk, s0, sizeof tk);
                memcpy(zn, z0, sizeof zn);
                loss = full_eval();
            } else {
                memcpy(tk, bt, sizeof tk);
                memcpy(zn, bz, sizeof zn);
                loss = full_eval();
                random_kick(4 + below(4));
            }
            T0 = 1.5 * base_T;
        }

        double t0 = cpu();
        while (1) {
            double now = cpu();
            if (now >= bud) break;
            double fr = (now - t0) / span;
            if (fr >= 1.0) break;
            double T = (fr >= 0.92) ? 0.0 : T0 * pow(T1 / T0, fr / 0.92);

            int rpick = below(1000);
            if (rpick < 10 && K > 1) {
                /* 1.0% zone swap (preserves zone histogram) */
                int p = below(K), q = below(K);
                if (zn[p] != zn[q] && tk[p] != tk[q] &&
                    !has_duplicate(tk[p], zn[q], p, q) &&
                    !has_duplicate(tk[q], zn[p], p, q)) {
                    long long g = zone_swap_op(p, q, 0);
                    ev++;
                    if (g <= 0 || (T > 0.0 && unit() < exp(-(double)g / T))) {
                        zone_swap_op(p, q, 1);
                        if (loss < best) save_best("zswap");
                    }
                }
                continue;
            }
            if (allow_zone_move && rpick < 15 && K > 1) {
                /* 0.5% zone move (keeps active zones >= 1) */
                int t = below(K);
                int nz = 1 + below(8);
                if (nz != zn[t] && zone_count(zn[t]) > 1 &&
                    !has_duplicate(tk[t], nz, t, -1)) {
                    long long g = zone_move_op(t, nz, 0);
                    ev++;
                    if (g <= 0 || (T > 0.0 && unit() < exp(-(double)g / T))) {
                        zone_move_op(t, nz, 1);
                        if (loss < best) save_best("zmove");
                    }
                }
                continue;
            }

            int t = below(K), a, b;
            do a = below(N); while (!((tk[t] >> a) & 1ULL));
            do b = below(N); while ((tk[t] >> b) & 1ULL);

            if (below(2)) {
                /* 2-ticket exchange: t swaps a->b, u swaps b->a */
                int u = -1;
                for (int i = 0, s = below(K); i < K; i++) {
                    int w = (s + i) % K;
                    if (w != t && ((tk[w] >> b) & 1ULL) && !((tk[w] >> a) & 1ULL)) {
                        u = w;
                        break;
                    }
                }
                if (u < 0) continue;
                uint64_t nt = (tk[t] & ~(1ULL << a)) | (1ULL << b);
                uint64_t nu = (tk[u] & ~(1ULL << b)) | (1ULL << a);
                if ((nt == nu && zn[t] == zn[u]) ||
                    (nt == tk[u] && zn[t] == zn[u]) ||
                    has_duplicate(nt, zn[t], t, u) ||
                    has_duplicate(nu, zn[u], t, u)) {
                    continue;
                }
                long long g = mv_commit(t, a, b);
                long long h = mv_eval(u, b, a);
                ev += 2;
                long long delta = g + h;
                if (delta <= 0 || (T > 0.0 && unit() < exp(-(double)delta / T))) {
                    mv_commit(u, b, a);
                    if (loss < best) save_best("exch");
                } else {
                    mv_commit(t, b, a);
                }
            } else {
                /* Single-number move: t swaps a->b */
                uint64_t nt = (tk[t] & ~(1ULL << a)) | (1ULL << b);
                if (has_duplicate(nt, zn[t], t, -1)) continue;
                long long g = mv_eval(t, a, b);
                ev++;
                if (g <= 0 || (T > 0.0 && unit() < exp(-(double)g / T))) {
                    mv_commit(t, a, b);
                    if (loss < best) save_best("move");
                }
            }
        }

        long long chk = full_eval();
        if (chk != loss) {
            round_mismatches++;
            fprintf(stderr, "MISMATCH round=%d chk=%lld loss=%lld\n", rd, chk, loss);
            return 3;
        }
        (void)flush_best(1);
        rd++;
    }

    memcpy(tk, bt, sizeof tk);
    memcpy(zn, bz, sizeof zn);
    long long final_full = full_eval();
    if (final_full != best) {
        fprintf(stderr, "FINAL_MISMATCH final_full=%lld best=%lld\n", final_full, best);
        return 3;
    }
    (void)flush_best(1);
    printf(
        "{\"K\":%d,\"seed\":%llu,\"zone_mode\":\"%s\",\"start_loss\":%lld,"
        "\"best_loss\":%lld,\"final_full_loss\":%lld,\"evaluations\":%lld,"
        "\"cpu_seconds\":%.2f,\"rounds\":%d,\"round_recheck_mismatches\":%d,"
        "\"tickets\":[",
        K,
        (unsigned long long)run_seed,
        run_zone_mode,
        start_loss,
        best,
        final_full,
        ev,
        cpu(),
        rd,
        round_mismatches
    );
    for (int t = 0; t < K; t++) {
        if (t > 0) printf(",");
        printf("[[");
        int first = 1;
        for (int i = 0; i < N; i++) {
            if ((bt[t] >> i) & 1ULL) {
                if (!first) printf(",");
                printf("%d", i + 1);
                first = 0;
            }
        }
        printf("],%d]", bz[t]);
    }
    printf("]}\n");
    return 0;
}

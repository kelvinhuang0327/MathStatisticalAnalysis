#define _POSIX_C_SOURCE 200809L

#include <inttypes.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

typedef uint64_t u64;
typedef int64_t i64;

enum { NUMBER_COUNT = 49, MAX_TICKETS = 54 };

#define ALL_NUMBERS ((1ULL << NUMBER_COUNT) - 1ULL)
#define POPCOUNT(value) __builtin_popcountll(value)
#define TRAILING_ZEROES(value) __builtin_ctzll(value)

static u64 tickets[MAX_TICKETS];
static u64 rng_state[2];
static uint8_t triple_cover[NUMBER_COUNT][NUMBER_COUNT][NUMBER_COUNT];
static u64 uncovered_third[NUMBER_COUNT][NUMBER_COUNT];
static int ticket_count;

static u64 random_u64(void) {
    u64 a = rng_state[0];
    u64 b = rng_state[1];
    rng_state[0] = b;
    a ^= a << 23;
    rng_state[1] = a ^ b ^ (a >> 17) ^ (b >> 26);
    return rng_state[1] + b;
}

static double random_unit(void) {
    return (double)(random_u64() >> 11) * (1.0 / 9007199254740992.0);
}

static double cpu_seconds(void) {
    struct timespec value;
    if (clock_gettime(CLOCK_PROCESS_CPUTIME_ID, &value) != 0) {
        perror("clock_gettime");
        exit(2);
    }
    return (double)value.tv_sec + (double)value.tv_nsec * 1e-9;
}

static void seed_rng(u64 seed) {
    rng_state[0] = seed * 0x9E3779B97F4A7C15ULL + 1ULL;
    rng_state[1] = seed ^ 0xD1B54A32D192ED03ULL;
    for (int i = 0; i < 20; i++) {
        (void)random_u64();
    }
}

static u64 greater_than(int value) {
    return ALL_NUMBERS & ~((1ULL << (value + 1)) - 1ULL);
}

static void apply_ticket(u64 ticket, int change) {
    int values[6];
    int size = 0;
    while (ticket != 0) {
        values[size++] = TRAILING_ZEROES(ticket);
        ticket &= ticket - 1ULL;
    }
    if (size != 6) {
        fprintf(stderr, "ticket must contain exactly 6 numbers\n");
        exit(2);
    }
    for (int i = 0; i < 6; i++) {
        for (int j = 0; j < 6; j++) {
            if (j == i) {
                continue;
            }
            for (int k = 0; k < 6; k++) {
                if (k == i || k == j) {
                    continue;
                }
                int a = values[i];
                int b = values[j];
                int c = values[k];
                int updated = (int)triple_cover[a][b][c] + change;
                if (updated < 0 || updated > UINT8_MAX) {
                    fprintf(stderr, "triple cover count out of range\n");
                    exit(2);
                }
                triple_cover[a][b][c] = (uint8_t)updated;
                if (updated == 0) {
                    uncovered_third[a][b] |= 1ULL << c;
                } else {
                    uncovered_third[a][b] &= ~(1ULL << c);
                }
            }
        }
    }
}

static void initialize_uncovered(void) {
    memset(triple_cover, 0, sizeof(triple_cover));
    for (int a = 0; a < NUMBER_COUNT; a++) {
        for (int b = 0; b < NUMBER_COUNT; b++) {
            uncovered_third[a][b] = ALL_NUMBERS & ~(1ULL << a) & ~(1ULL << b);
        }
    }
    for (int i = 0; i < ticket_count; i++) {
        apply_ticket(tickets[i], 1);
    }
}

static i64 exact_losing_sets(void) {
    i64 losing = 0;
    for (int a = 0; a < 43; a++) {
        for (int b = a + 1; b < 44; b++) {
            u64 c2 = uncovered_third[a][b] & greater_than(b);
            for (u64 q = c2; q != 0; q &= q - 1ULL) {
                int c = TRAILING_ZEROES(q);
                u64 c3 = c2 & uncovered_third[a][c] & uncovered_third[b][c] & greater_than(c);
                for (u64 r = c3; r != 0; r &= r - 1ULL) {
                    int d = TRAILING_ZEROES(r);
                    u64 c4 = c3 & uncovered_third[a][d] & uncovered_third[b][d]
                        & uncovered_third[c][d] & greater_than(d);
                    for (u64 w = c4; w != 0; w &= w - 1ULL) {
                        int e = TRAILING_ZEROES(w);
                        u64 c5 = c4 & uncovered_third[a][e] & uncovered_third[b][e]
                            & uncovered_third[c][e] & uncovered_third[d][e] & greater_than(e);
                        for (u64 v = c5; v != 0; v &= v - 1ULL) {
                            int f = TRAILING_ZEROES(v);
                            u64 c6 = c5 & uncovered_third[a][f] & uncovered_third[b][f]
                                & uncovered_third[c][f] & uncovered_third[d][f]
                                & uncovered_third[e][f] & greater_than(f);
                            losing += POPCOUNT(c6);
                        }
                    }
                }
            }
        }
    }
    return losing;
}

static int subset_triples_are_uncovered(const int *inside, int size) {
    for (int i = 0; i < size; i++) {
        for (int j = i + 1; j < size; j++) {
            for (int k = j + 1; k < size; k++) {
                if ((uncovered_third[inside[i]][inside[j]] & (1ULL << inside[k])) == 0) {
                    return 0;
                }
            }
        }
    }
    return 1;
}

/* Count losing seven-number sets covered by one ticket, with all triples from
 * the other tickets still absent. Each set is counted once by its exact
 * intersection with this ticket (3, 4, 5, or 6 numbers). */
static i64 ticket_coverage(u64 ticket) {
    int values[6];
    int size = 0;
    while (ticket != 0) {
        values[size++] = TRAILING_ZEROES(ticket);
        ticket &= ticket - 1ULL;
    }
    if (size != 6) {
        fprintf(stderr, "ticket must contain exactly 6 numbers\n");
        exit(2);
    }

    i64 total = 0;
    u64 full_ticket = 0;
    for (int i = 0; i < 6; i++) {
        full_ticket |= 1ULL << values[i];
    }

    for (unsigned subset = 0; subset < (1U << 6); subset++) {
        int inside[6];
        int inside_size = 0;
        for (int i = 0; i < 6; i++) {
            if ((subset & (1U << i)) != 0) {
                inside[inside_size++] = values[i];
            }
        }
        if (inside_size < 3) {
            continue;
        }
        if (!subset_triples_are_uncovered(inside, inside_size)) {
            continue;
        }

        u64 allowed = ALL_NUMBERS & ~full_ticket;
        for (int i = 0; i < inside_size; i++) {
            for (int j = i + 1; j < inside_size; j++) {
                allowed &= uncovered_third[inside[i]][inside[j]];
            }
        }
        if (allowed == 0) {
            continue;
        }

        int outside_size = 7 - inside_size;
        u64 mixed_neighbors[NUMBER_COUNT] = {0};
        for (u64 q = allowed; q != 0; q &= q - 1ULL) {
            int outside = TRAILING_ZEROES(q);
            u64 neighbors = allowed;
            for (int i = 0; i < inside_size; i++) {
                neighbors &= uncovered_third[inside[i]][outside];
            }
            mixed_neighbors[outside] = neighbors;
        }

        if (outside_size == 1) {
            total += POPCOUNT(allowed);
            continue;
        }

        for (u64 q = allowed; q != 0; q &= q - 1ULL) {
            int a = TRAILING_ZEROES(q);
            u64 b_values = mixed_neighbors[a] & greater_than(a);
            if (outside_size == 2) {
                total += POPCOUNT(b_values);
                continue;
            }
            for (u64 r = b_values; r != 0; r &= r - 1ULL) {
                int b = TRAILING_ZEROES(r);
                u64 c_values = mixed_neighbors[a] & mixed_neighbors[b]
                    & uncovered_third[a][b] & greater_than(b);
                if (outside_size == 3) {
                    total += POPCOUNT(c_values);
                    continue;
                }
                for (u64 s = c_values; s != 0; s &= s - 1ULL) {
                    int c = TRAILING_ZEROES(s);
                    u64 d_values = mixed_neighbors[a] & mixed_neighbors[b]
                        & mixed_neighbors[c] & uncovered_third[a][b]
                        & uncovered_third[a][c] & uncovered_third[b][c] & greater_than(c);
                    total += POPCOUNT(d_values);
                }
            }
        }
    }
    return total;
}

static i64 single_delta(int index, int remove_number, int add_number) {
    u64 old_ticket = tickets[index];
    u64 new_ticket = old_ticket ^ (1ULL << remove_number) ^ (1ULL << add_number);
    apply_ticket(old_ticket, -1);
    i64 change = ticket_coverage(old_ticket) - ticket_coverage(new_ticket);
    apply_ticket(old_ticket, 1);
    return change;
}

static i64 exchange_delta(int first, int second, int first_out, int second_out) {
    u64 old_first = tickets[first];
    u64 old_second = tickets[second];
    u64 new_first = old_first ^ (1ULL << first_out) ^ (1ULL << second_out);
    u64 new_second = old_second ^ (1ULL << first_out) ^ (1ULL << second_out);

    apply_ticket(old_first, -1);
    i64 change = ticket_coverage(old_first) - ticket_coverage(new_first);
    apply_ticket(new_first, 1);

    apply_ticket(old_second, -1);
    change += ticket_coverage(old_second) - ticket_coverage(new_second);
    apply_ticket(old_second, 1);

    apply_ticket(new_first, -1);
    apply_ticket(old_first, 1);
    return change;
}

static int is_duplicate(u64 candidate, int excluded_first, int excluded_second) {
    for (int i = 0; i < ticket_count; i++) {
        if (i != excluded_first && i != excluded_second && tickets[i] == candidate) {
            return 1;
        }
    }
    return 0;
}

static void print_tickets(const u64 *values) {
    for (int i = 0; i < ticket_count; i++) {
        u64 current = values[i];
        while (current != 0) {
            printf(" %d", TRAILING_ZEROES(current) + 1);
            current &= current - 1ULL;
        }
    }
}

static int accept_change(i64 change, double temperature) {
    return change <= 0 || random_unit() < exp(-(double)change / temperature);
}

static int choose_single_move(int *index, int *remove_number, int *add_number) {
    for (int attempt = 0; attempt < 10000; attempt++) {
        int k = (int)(random_u64() % (u64)ticket_count);
        u64 current = tickets[k];
        int remove = (int)(random_u64() % 49ULL);
        if ((current & (1ULL << remove)) == 0) {
            continue;
        }
        int add = (int)(random_u64() % 49ULL);
        if ((current & (1ULL << add)) != 0) {
            continue;
        }
        u64 candidate = current ^ (1ULL << remove) ^ (1ULL << add);
        if (is_duplicate(candidate, k, -1)) {
            continue;
        }
        *index = k;
        *remove_number = remove;
        *add_number = add;
        return 1;
    }
    return 0;
}

static int choose_exchange_move(int *first, int *second, int *first_out, int *second_out) {
    if (ticket_count < 2) {
        return 0;
    }
    for (int attempt = 0; attempt < 10000; attempt++) {
        int k = (int)(random_u64() % (u64)ticket_count);
        int l = (int)(random_u64() % (u64)ticket_count);
        if (k == l) {
            continue;
        }
        u64 first_only = tickets[k] & ~tickets[l];
        u64 second_only = tickets[l] & ~tickets[k];
        if (first_only == 0 || second_only == 0) {
            continue;
        }
        int first_out_value = (int)(random_u64() % (u64)POPCOUNT(first_only));
        u64 cursor = first_only;
        while (first_out_value-- > 0) {
            cursor &= cursor - 1ULL;
        }
        int a = TRAILING_ZEROES(cursor);
        int second_out_value = (int)(random_u64() % (u64)POPCOUNT(second_only));
        cursor = second_only;
        while (second_out_value-- > 0) {
            cursor &= cursor - 1ULL;
        }
        int b = TRAILING_ZEROES(cursor);
        u64 new_first = tickets[k] ^ (1ULL << a) ^ (1ULL << b);
        u64 new_second = tickets[l] ^ (1ULL << a) ^ (1ULL << b);
        if (new_first == new_second || is_duplicate(new_first, k, l)
            || is_duplicate(new_second, k, l)) {
            continue;
        }
        *first = k;
        *second = l;
        *first_out = a;
        *second_out = b;
        return 1;
    }
    return 0;
}

static int load_tickets(int argc, char **argv, int offset, int expected_argc) {
    int needed = offset + 6 * ticket_count;
    if (argc < needed) {
        fprintf(stderr, "expected %d ticket numbers, received %d\n", 6 * ticket_count,
            argc - offset);
        return 0;
    }
    for (int k = 0; k < ticket_count; k++) {
        u64 mask = 0;
        for (int j = 0; j < 6; j++) {
            char *end = NULL;
            long parsed = strtol(argv[offset + 6 * k + j], &end, 10);
            if (end == argv[offset + 6 * k + j] || *end != '\0' || parsed < 1 || parsed > 49) {
                fprintf(stderr, "ticket numbers must be integers from 1 through 49\n");
                return 0;
            }
            u64 bit = 1ULL << (parsed - 1);
            if ((mask & bit) != 0) {
                fprintf(stderr, "ticket %d contains a duplicate number\n", k + 1);
                return 0;
            }
            mask |= bit;
        }
        for (int previous = 0; previous < k; previous++) {
            if (tickets[previous] == mask) {
                fprintf(stderr, "portfolio contains duplicate tickets\n");
                return 0;
            }
        }
        tickets[k] = mask;
    }
    if (argc != expected_argc) {
        fprintf(stderr, "unexpected trailing arguments\n");
        return 0;
    }
    return 1;
}

static void print_result(const char *kind, i64 losing, double elapsed, u64 seed,
    const char *method, const u64 *values) {
    printf("%s k=%d losing=%" PRId64 " cpu=%.6f seed=%" PRIu64 " method=%s tickets=",
        kind, ticket_count, losing, elapsed, seed, method);
    print_tickets(values);
    putchar('\n');
    fflush(stdout);
}

static int self_check(int argc, char **argv) {
    if (argc < 6) {
        fprintf(stderr, "usage: self-check K seed steps <6*K ticket numbers> [--inject-delta-error]\n");
        return 2;
    }
    ticket_count = atoi(argv[2]);
    if (ticket_count < 1 || ticket_count > MAX_TICKETS) {
        fprintf(stderr, "ticket count must be in 1..%d\n", MAX_TICKETS);
        return 2;
    }
    u64 seed = (u64)strtoull(argv[3], NULL, 10);
    int steps = atoi(argv[4]);
    if (steps < 1) {
        fprintf(stderr, "self-check steps must be positive\n");
        return 2;
    }
    int inject_error = argc > 5 && strcmp(argv[argc - 1], "--inject-delta-error") == 0;
    int expected_argc = 5 + 6 * ticket_count + inject_error;
    if (argc != expected_argc || !load_tickets(argc, argv, 5, expected_argc)) {
        return 2;
    }
    seed_rng(seed);
    initialize_uncovered();
    i64 current = exact_losing_sets();
    i64 start_losing = current;
    int completed = 0;
    i64 cumulative_difference = 0;
    int mismatches = 0;
    for (int step = 0; step < steps; step++) {
        int use_exchange = ticket_count > 1 && (random_u64() & 1ULL) != 0;
        i64 change = 0;
        int first = 0;
        int second = 0;
        int out_a = 0;
        int out_b = 0;
        if (use_exchange && choose_exchange_move(&first, &second, &out_a, &out_b)) {
            change = exchange_delta(first, second, out_a, out_b);
            if (inject_error && completed == 0) {
                change++;
            }
            u64 old_first = tickets[first];
            u64 old_second = tickets[second];
            u64 new_first = old_first ^ (1ULL << out_a) ^ (1ULL << out_b);
            u64 new_second = old_second ^ (1ULL << out_a) ^ (1ULL << out_b);
            apply_ticket(old_first, -1);
            apply_ticket(old_second, -1);
            tickets[first] = new_first;
            tickets[second] = new_second;
            apply_ticket(new_first, 1);
            apply_ticket(new_second, 1);
        } else {
            if (!choose_single_move(&first, &out_a, &out_b)) {
                fprintf(stderr, "could not find a legal single move\n");
                return 2;
            }
            change = single_delta(first, out_a, out_b);
            if (inject_error && completed == 0) {
                change++;
            }
            u64 old_ticket = tickets[first];
            u64 new_ticket = old_ticket ^ (1ULL << out_a) ^ (1ULL << out_b);
            apply_ticket(old_ticket, -1);
            tickets[first] = new_ticket;
            apply_ticket(new_ticket, 1);
        }
        i64 actual = exact_losing_sets();
        i64 predicted = current + change;
        i64 difference = predicted - actual;
        if (difference != 0) {
            mismatches++;
            printf("SELF_CHECK_FAIL step=%d predicted=%" PRId64 " actual=%" PRId64
                " diff=%" PRId64 "\n", completed + 1, predicted, actual, difference);
            return 1;
        }
        cumulative_difference += difference;
        current = actual;
        completed++;
    }
    printf("SELF_CHECK_PASS k=%d steps=%d diff=%" PRId64 " mismatches=%d start=%" PRId64
        " losing=%" PRId64 "\n", ticket_count, completed, cumulative_difference, mismatches,
        start_losing, current);
    return 0;
}

static int search(int argc, char **argv) {
    if (argc < 9) {
        fprintf(stderr, "usage: search K cpu-seconds seed start-temp end-temp method <6*K ticket numbers>\n");
        return 2;
    }
    ticket_count = atoi(argv[2]);
    if (ticket_count < 1 || ticket_count > MAX_TICKETS) {
        fprintf(stderr, "ticket count must be in 1..%d\n", MAX_TICKETS);
        return 2;
    }
    double cpu_limit = atof(argv[3]);
    u64 seed = (u64)strtoull(argv[4], NULL, 10);
    double hot = atof(argv[5]);
    double cold = atof(argv[6]);
    const char *method = argv[7];
    if (cpu_limit <= 0 || hot <= 0 || cold <= 0 || cold > hot
        || (strcmp(method, "single") != 0 && strcmp(method, "exchange") != 0
            && strcmp(method, "mixed") != 0)) {
        fprintf(stderr, "invalid CPU limit, temperature, or method\n");
        return 2;
    }
    if (argc != 8 + 6 * ticket_count || !load_tickets(argc, argv, 8, argc)) {
        return 2;
    }
    seed_rng(seed);
    initialize_uncovered();
    i64 current = exact_losing_sets();
    i64 start_score = current;
    i64 best = current;
    u64 best_tickets[MAX_TICKETS];
    memcpy(best_tickets, tickets, sizeof(best_tickets));
    print_result("START", current, 0.0, seed, method, tickets);

    double start_cpu = cpu_seconds();
    double elapsed = 0.0;
    double last_heartbeat = 0.0;
    double temperature = hot;
    u64 evaluations = 0;
    u64 accepted = 0;
    while (1) {
        if ((evaluations & 15ULL) == 0) {
            elapsed = cpu_seconds() - start_cpu;
            if (elapsed >= cpu_limit) {
                break;
            }
            if (elapsed - last_heartbeat >= 10.0) {
                printf("HEARTBEAT k=%d cpu=%.6f current=%" PRId64 " best=%" PRId64
                    " evaluations=%" PRIu64 "\n", ticket_count, elapsed, current, best,
                    evaluations);
                fflush(stdout);
                last_heartbeat = elapsed;
            }
            double progress = elapsed / cpu_limit;
            temperature = hot * pow(cold / hot, progress);
        }

        int use_exchange = strcmp(method, "exchange") == 0
            || (strcmp(method, "mixed") == 0 && random_u64() % 100ULL >= 55ULL);
        int first = 0;
        int second = 0;
        int out_a = 0;
        int out_b = 0;
        i64 change = 0;
        if (use_exchange) {
            if (!choose_exchange_move(&first, &second, &out_a, &out_b)) {
                evaluations++;
                continue;
            }
            change = exchange_delta(first, second, out_a, out_b);
        } else {
            if (!choose_single_move(&first, &out_a, &out_b)) {
                evaluations++;
                continue;
            }
            change = single_delta(first, out_a, out_b);
        }
        evaluations++;
        if (!accept_change(change, temperature)) {
            continue;
        }

        if (use_exchange) {
            u64 old_first = tickets[first];
            u64 old_second = tickets[second];
            u64 new_first = old_first ^ (1ULL << out_a) ^ (1ULL << out_b);
            u64 new_second = old_second ^ (1ULL << out_a) ^ (1ULL << out_b);
            apply_ticket(old_first, -1);
            apply_ticket(old_second, -1);
            tickets[first] = new_first;
            tickets[second] = new_second;
            apply_ticket(new_first, 1);
            apply_ticket(new_second, 1);
        } else {
            u64 old_ticket = tickets[first];
            u64 new_ticket = old_ticket ^ (1ULL << out_a) ^ (1ULL << out_b);
            apply_ticket(old_ticket, -1);
            tickets[first] = new_ticket;
            apply_ticket(new_ticket, 1);
        }
        current += change;
        accepted++;
        if (current < best) {
            best = current;
            memcpy(best_tickets, tickets, sizeof(best_tickets));
            elapsed = cpu_seconds() - start_cpu;
            print_result("IMPROVE", best, elapsed, seed, method, best_tickets);
        }
    }

    elapsed = cpu_seconds() - start_cpu;
    i64 current_check = exact_losing_sets();
    for (int i = 0; i < ticket_count; i++) {
        apply_ticket(tickets[i], -1);
    }
    memcpy(tickets, best_tickets, sizeof(tickets));
    for (int i = 0; i < ticket_count; i++) {
        apply_ticket(tickets[i], 1);
    }
    i64 best_check = exact_losing_sets();
    printf("FINAL k=%d start=%" PRId64 " current=%" PRId64 " current_check=%" PRId64
        " best=%" PRId64 " best_check=%" PRId64 " cpu=%.6f evaluations=%" PRIu64
        " accepted=%" PRIu64 " seed=%" PRIu64 " method=%s\n",
        ticket_count, start_score, current,
        current_check, best, best_check, elapsed, evaluations, accepted, seed, method);
    print_result("BEST", best_check, elapsed, seed, method, best_tickets);
    return current == current_check && best == best_check ? 0 : 1;
}

int main(int argc, char **argv) {
    if (argc >= 2 && strcmp(argv[1], "self-check") == 0) {
        return self_check(argc, argv);
    }
    if (argc >= 2 && strcmp(argv[1], "search") == 0) {
        return search(argc, argv);
    }
    fprintf(stderr, "use 'self-check' or 'search'\n");
    return 2;
}

/* Small memory and calculation test, built and run by memtest.py.
 * Uses 3 threads on cores 1-3, the same cores the AI uses.
 * Prints one line:  calc_ghz  read_gbs  ram_ns  l3_ns
 */
#define _GNU_SOURCE
#include <pthread.h>
#include <sched.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define THREADS 3
#define BUF_MB 192              /* per thread, far bigger than the caches */
#define LINE 64
static volatile uint64_t sink;
static pthread_barrier_t gate;
static double seconds = 1.0;

static double now(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec + t.tv_nsec * 1e-9;
}

static void pin(int core) {
#ifdef __linux__
    cpu_set_t s;
    CPU_ZERO(&s);
    CPU_SET(core, &s);
    if (sched_setaffinity(0, sizeof s, &s)) { perror("pin"); exit(1); }
#else
    (void)core;
#endif
}

static void *xalloc(size_t n) {
    void *p = malloc(n);
    if (!p) { fprintf(stderr, "not enough memory\n"); exit(1); }
    return p;
}

typedef struct { int core; double gbs; } job;

/* Read a big block from start to end, over and over (like reading the AI's weights). */
static void *reader(void *arg) {
    job *j = arg;
    pin(j->core);
    size_t n = (size_t)BUF_MB << 20, words = n / 8, step = (1 << 20) / 8, pos = 0;
    uint64_t *b = xalloc(n), sum = 0;
    for (size_t i = 0; i < words; i++) b[i] = i;
    pthread_barrier_wait(&gate);
    double t0 = now(), t;
    size_t bytes = 0;
    do {
        const uint64_t *p = b + pos;
        for (size_t i = 0; i < step; i++) sum += p[i];
        pos = (pos + step) % words;
        bytes += step * 8;
    } while ((t = now()) - t0 < seconds);
    j->gbs = bytes / (t - t0) / 1e9;
    sink = sum;
    free(b);
    return NULL;
}

/* Jump around at random; each jump must finish before the next can start. Returns ns per jump. */
static double chase(size_t bytes) {
    size_t n = bytes / LINE, k = LINE / sizeof(void *);
    void **b = xalloc(bytes);
    size_t *order = xalloc(n * sizeof *order);
    uint64_t r = 88172645463325252ull;
    for (size_t i = 0; i < n; i++) order[i] = i;
    for (size_t i = n - 1; i > 0; i--) {
        r ^= r << 13; r ^= r >> 7; r ^= r << 17;
        size_t x = r % (i + 1), tmp = order[i];
        order[i] = order[x]; order[x] = tmp;
    }
    for (size_t i = 0; i < n; i++) b[order[i] * k] = &b[order[(i + 1) % n] * k];
    void **p = &b[order[0] * k];
    for (size_t i = 0; i < n; i++) p = *p;             /* settle in */
    double t0 = now(), t;
    size_t jumps = 0;
    do {
        for (int i = 0; i < 20000; i++) p = *p;
        jumps += 20000;
    } while ((t = now()) - t0 < seconds);
    sink = (uint64_t)(uintptr_t)p;
    free(order);
    free(b);
    return (t - t0) / jumps * 1e9;
}

/* A chain of additions that never touches memory: one per clock tick on the Pi 5. */
static double calc(void) {
    uint64_t x = sink | 1, n = 0;
    double t0 = now(), t;
    do {
        for (int i = 0; i < 100000; i++) {
#if defined(__aarch64__)
            __asm__ volatile("add %0,%0,#1\nadd %0,%0,#1\nadd %0,%0,#1\nadd %0,%0,#1\nadd %0,%0,#1\n"
                             "add %0,%0,#1\nadd %0,%0,#1\nadd %0,%0,#1\nadd %0,%0,#1\nadd %0,%0,#1" : "+r"(x));
#else
            __asm__ volatile("add $1,%0\nadd $1,%0\nadd $1,%0\nadd $1,%0\nadd $1,%0\n"
                             "add $1,%0\nadd $1,%0\nadd $1,%0\nadd $1,%0\nadd $1,%0" : "+r"(x));
#endif
        }
        n += 1000000;
    } while ((t = now()) - t0 < seconds);
    sink = x;
    return n / (t - t0) / 1e9;
}

int main(int argc, char **argv) {
    if (argc > 1) seconds = atof(argv[1]);
    pthread_t th[THREADS];
    job jobs[THREADS];
    double gbs = 0;
    pthread_barrier_init(&gate, NULL, THREADS);
    for (int i = 0; i < THREADS; i++) {
        jobs[i].core = i + 1;
        if (pthread_create(&th[i], NULL, reader, &jobs[i])) { fprintf(stderr, "thread failed\n"); return 1; }
    }
    for (int i = 0; i < THREADS; i++) { pthread_join(th[i], NULL); gbs += jobs[i].gbs; }
    pin(1);
    double ghz = calc();
    double ram = chase((size_t)128 << 20);
    double l3 = chase((size_t)1 << 20);                /* fits the shared 2 MB cache, not the 512 KB one */
    printf("%.4f %.4f %.3f %.3f\n", ghz, gbs, ram, l3);
    return 0;
}

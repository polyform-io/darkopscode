// Measures the clock each thread actually runs at: a chain of dependent
// register adds retires one per cycle on any x86-64 core, so cycles are known.
#define _GNU_SOURCE
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>

#define ADDS_PER_ITERATION 20
#define ITERATIONS 50000000ULL

static double now_seconds(void) {
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (double)now.tv_sec + (double)now.tv_nsec / 1e9;
}

static void *add_chain(void *elapsed) {
    uint64_t value = 0;
    // A register operand, not an immediate: renamers can fold immediate adds.
    uint64_t step = 1;
    double start = now_seconds();
    for (uint64_t iteration = 0; iteration < ITERATIONS; iteration++) {
        __asm__ volatile(".rept 20\n\tadd %1, %0\n\t.endr" : "+r"(value) : "r"(step));
    }
    *(double *)elapsed = now_seconds() - start;
    return NULL;
}

int main(int argc, char **argv) {
    int threads = argc > 1 ? atoi(argv[1]) : 1;
    if (threads < 1) {
        return 2;
    }
    pthread_t *handles = calloc((size_t)threads, sizeof *handles);
    double *elapsed = calloc((size_t)threads, sizeof *elapsed);
    if (handles == NULL || elapsed == NULL) {
        return 2;
    }
    double start = now_seconds();
    for (int index = 0; index < threads; index++) {
        if (pthread_create(&handles[index], NULL, add_chain, &elapsed[index]) != 0) {
            return 2;
        }
    }
    for (int index = 0; index < threads; index++) {
        pthread_join(handles[index], NULL);
    }
    double wall = now_seconds() - start;
    double cycles = (double)ADDS_PER_ITERATION * (double)ITERATIONS;
    printf("{\"threads\": %d, \"wallSeconds\": %.3f, \"totalMHz\": %.0f, \"perThreadMHz\": [",
           threads, wall, cycles * threads / wall / 1e6);
    for (int index = 0; index < threads; index++) {
        printf("%s%.0f", index ? ", " : "", cycles / elapsed[index] / 1e6);
    }
    printf("]}\n");
    return 0;
}

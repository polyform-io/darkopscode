// Disk speed in the current directory: sequential write and read, 4k random
// reads one at a time, and 4k writes each made durable. Direct I/O where the
// filesystem allows it; each test stops at its size or after two seconds.
#define _GNU_SOURCE
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#define SEQUENTIAL_BLOCK (1 << 20)
#define RANDOM_BLOCK 4096
#define FILE_BYTES (1LL << 30)
#define SECONDS_PER_TEST 2.0
#define MAX_SAMPLES 1000000

static int direct = 1;
static uint64_t random_state = 0x9E3779B97F4A7C15ULL;

static double now_seconds(void) {
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (double)now.tv_sec + (double)now.tv_nsec / 1e9;
}

static uint64_t next_random(void) {
    random_state ^= random_state << 13;
    random_state ^= random_state >> 7;
    random_state ^= random_state << 17;
    return random_state;
}

static int open_file(const char *path, int flags) {
    int descriptor = direct ? open(path, flags | O_DIRECT, 0600) : -1;
    if (descriptor < 0) {
        direct = 0;
        descriptor = open(path, flags, 0600);
    }
    return descriptor;
}

static int compare_doubles(const void *left, const void *right) {
    double difference = *(const double *)left - *(const double *)right;
    return (difference > 0) - (difference < 0);
}

static double p99_microseconds(double *samples, long count) {
    if (count == 0) {
        return 0;
    }
    qsort(samples, (size_t)count, sizeof *samples, compare_doubles);
    return samples[(long)((double)count * 0.99)] * 1e6;
}

int main(void) {
    char *buffer;
    double *samples = malloc(MAX_SAMPLES * sizeof *samples);
    if (posix_memalign((void **)&buffer, 4096, SEQUENTIAL_BLOCK) != 0 || samples == NULL) {
        return 2;
    }
    // Random bytes, so storage that compresses or deduplicates gains nothing.
    for (size_t offset = 0; offset < SEQUENTIAL_BLOCK; offset += sizeof(uint64_t)) {
        uint64_t value = next_random();
        memcpy(buffer + offset, &value, sizeof value);
    }

    int file = open_file("disk-test.data", O_CREAT | O_TRUNC | O_RDWR);
    if (file < 0) {
        return 2;
    }
    long long written = 0;
    double start = now_seconds();
    while (written < FILE_BYTES && now_seconds() - start < SECONDS_PER_TEST) {
        if (pwrite(file, buffer, SEQUENTIAL_BLOCK, written) != SEQUENTIAL_BLOCK) {
            return 3;
        }
        written += SEQUENTIAL_BLOCK;
    }
    fdatasync(file);
    double write_seconds = now_seconds() - start;

    long long read_bytes = 0;
    start = now_seconds();
    while (read_bytes < written && now_seconds() - start < SECONDS_PER_TEST) {
        if (pread(file, buffer, SEQUENTIAL_BLOCK, read_bytes) != SEQUENTIAL_BLOCK) {
            return 4;
        }
        read_bytes += SEQUENTIAL_BLOCK;
    }
    double read_seconds = now_seconds() - start;

    long long blocks = written / RANDOM_BLOCK;
    long random_reads = 0;
    start = now_seconds();
    while (now_seconds() - start < SECONDS_PER_TEST) {
        double before = now_seconds();
        off_t offset = (off_t)(next_random() % (uint64_t)blocks) * RANDOM_BLOCK;
        if (pread(file, buffer, RANDOM_BLOCK, offset) != RANDOM_BLOCK) {
            return 5;
        }
        if (random_reads < MAX_SAMPLES) {
            samples[random_reads] = now_seconds() - before;
        }
        random_reads++;
    }
    double random_seconds = now_seconds() - start;
    double random_p99 = p99_microseconds(samples, random_reads < MAX_SAMPLES ? random_reads : MAX_SAMPLES);
    close(file);
    unlink("disk-test.data");

    file = open_file("disk-test.sync", O_CREAT | O_TRUNC | O_WRONLY);
    if (file < 0) {
        return 2;
    }
    long synced_writes = 0;
    start = now_seconds();
    while (now_seconds() - start < SECONDS_PER_TEST) {
        double before = now_seconds();
        if (pwrite(file, buffer, RANDOM_BLOCK, (off_t)synced_writes * RANDOM_BLOCK) != RANDOM_BLOCK) {
            return 6;
        }
        fdatasync(file);
        if (synced_writes < MAX_SAMPLES) {
            samples[synced_writes] = now_seconds() - before;
        }
        synced_writes++;
    }
    double synced_seconds = now_seconds() - start;
    double synced_p99 = p99_microseconds(samples, synced_writes < MAX_SAMPLES ? synced_writes : MAX_SAMPLES);
    close(file);
    unlink("disk-test.sync");

    printf("{\"direct\": %s, \"seqWriteMiBps\": %.0f, \"seqWriteMiB\": %lld, \"seqReadMiBps\": %.0f, "
           "\"randReadQd1Iops\": %.0f, \"randReadQd1P99us\": %.1f, "
           "\"syncWriteIops\": %.0f, \"syncWriteP99us\": %.1f}\n",
           direct ? "true" : "false", (double)written / write_seconds / (1 << 20), written >> 20,
           (double)read_bytes / read_seconds / (1 << 20), (double)random_reads / random_seconds,
           random_p99, (double)synced_writes / synced_seconds, synced_p99);
    return 0;
}

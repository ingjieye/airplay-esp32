#pragma once
#include <stdint.h>
#include <stddef.h>
#include <string.h>

// Single producer / single consumer. Discard is consumer-only and requires the
// producer to be quiescent (the output flush handshake already guarantees it).
// In particular, no reset ever touches the large PSRAM backing allocation.
typedef struct {
    uint8_t *data;
    size_t size;
    size_t head, tail;
} pcm_ring_t;

static inline size_t pcm_ring_used(const pcm_ring_t *r)
{
    size_t tail = __atomic_load_n(&r->tail, __ATOMIC_ACQUIRE);
    size_t head = __atomic_load_n(&r->head, __ATOMIC_ACQUIRE);
    return head >= tail ? head - tail : r->size - tail + head;
}

static inline size_t pcm_ring_space(const pcm_ring_t *r)
{
    return r->size - 1 - pcm_ring_used(r);
}

static inline size_t pcm_ring_write(pcm_ring_t *r, const void *src, size_t n)
{
    size_t head = __atomic_load_n(&r->head, __ATOMIC_RELAXED);
    size_t space = pcm_ring_space(r);
    if (n > space) n = space;
    size_t first = n < r->size - head ? n : r->size - head;
    memcpy(r->data + head, src, first);
    memcpy(r->data, (const uint8_t *)src + first, n - first);
    __atomic_store_n(&r->head, (head + n) % r->size, __ATOMIC_RELEASE);
    return n;
}

static inline size_t pcm_ring_read(pcm_ring_t *r, void *dst, size_t n)
{
    size_t tail = __atomic_load_n(&r->tail, __ATOMIC_RELAXED);
    size_t used = pcm_ring_used(r);
    if (n > used) n = used;
    size_t first = n < r->size - tail ? n : r->size - tail;
    memcpy(dst, r->data + tail, first);
    memcpy((uint8_t *)dst + first, r->data, n - first);
    __atomic_store_n(&r->tail, (tail + n) % r->size, __ATOMIC_RELEASE);
    return n;
}

static inline void pcm_ring_discard(pcm_ring_t *r)
{
    __atomic_store_n(&r->tail, __atomic_load_n(&r->head, __ATOMIC_ACQUIRE), __ATOMIC_RELEASE);
}

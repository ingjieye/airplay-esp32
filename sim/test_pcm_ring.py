#!/usr/bin/env python3
"""Exercise the actual PCM ring across wrap, concurrent access and discard."""
from pathlib import Path
import re
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SOURCE = r'''
#include <assert.h>
#include <pthread.h>
#include <sched.h>
#include <stdlib.h>
#include <sys/mman.h>
#include "pcm_ring.h"
#define TOTAL 2000000
static uint8_t storage[1033];
static pcm_ring_t ring = {.data = storage + 1, .size = 1031};
static void *produce(void *unused) {
    uint8_t bytes[257];
    for (size_t pos = 0; pos < TOTAL;) {
        size_t n = TOTAL - pos < sizeof bytes ? TOTAL - pos : sizeof bytes;
        for (size_t i = 0; i < n; i++) bytes[i] = (pos + i) % 251;
        size_t wrote = pcm_ring_write(&ring, bytes, n);
        pos += wrote;
        if (!wrote) sched_yield();
    }
    return NULL;
}
int main(void) {
    // A discard must not access PSRAM at all, even at full production capacity.
    // PROT_NONE faults on both reads and writes; this catches a reset-time scrub.
    size_t capacity = 768 * 1024 + 1;
    void *inaccessible = mmap(NULL, capacity, PROT_NONE, MAP_PRIVATE | MAP_ANON, -1, 0);
    assert(inaccessible != MAP_FAILED);
    pcm_ring_t full = {.data = inaccessible, .size = capacity, .head = capacity - 1};
    pcm_ring_discard(&full);
    assert(!pcm_ring_used(&full) && pcm_ring_space(&full) == capacity - 1);
    munmap(inaccessible, capacity);
    memset(storage, 0xA5, sizeof storage);
    pthread_t writer;
    assert(!pthread_create(&writer, NULL, produce, NULL));
    uint8_t bytes[383];
    for (size_t pos = 0; pos < TOTAL;) {
        size_t n = pcm_ring_read(&ring, bytes, sizeof bytes);
        for (size_t i = 0; i < n; i++) assert(bytes[i] == (pos + i) % 251);
        pos += n;
        if (!n) sched_yield();
    }
    pthread_join(writer, NULL);
    assert(!pcm_ring_used(&ring) && pcm_ring_space(&ring) == 1030);
    assert(storage[0] == 0xA5 && storage[1032] == 0xA5);
    for (unsigned step = 0; step < 1000; step++) {
        memset(bytes, step % 251, sizeof bytes);
        assert(pcm_ring_write(&ring, bytes, sizeof bytes) == sizeof bytes);
        uint8_t before[sizeof storage];
        memcpy(before, storage, sizeof storage);
        pcm_ring_discard(&ring);
        assert(!pcm_ring_used(&ring));
        assert(!memcmp(before, storage, sizeof storage));
        assert(pcm_ring_write(&ring, bytes, 8) == 8);
        uint8_t out[8];
        assert(pcm_ring_read(&ring, out, sizeof out) == sizeof out);
        assert(!memcmp(out, bytes, sizeof out));
    }
    return 0;
}
'''

with tempfile.TemporaryDirectory(prefix='airplay-pcm-ring-') as folder:
    p = Path(folder)
    (p / 'test.c').write_text(SOURCE)
    subprocess.run(['cc', '-O2', '-Wall', '-Wextra', '-Werror', '-Wno-unused-parameter',
                    '-fsanitize=undefined', '-pthread', '-I', str(ROOT / 'main/livelab'),
                    str(p / 'test.c'), '-o', str(p / 'test')], check=True)
    subprocess.run([str(p / 'test')], check=True, timeout=30)
print('PASS: concurrent PCM ring, 2 MB across wrap; 1000 discards leave backing memory untouched')
for name in ['output.c', 'player.c']:
    source = (ROOT / 'main/livelab' / name).read_text()
    # IDF 6.1 assertion-enabled Reset scrubs the whole allocation inside a
    # critical section. It must never return to these real-time paths.
    assert not re.search(r'\bxStreamBufferReset\s*\(', source), f'{name}: interrupt-masking reset reintroduced'
print('PASS: 768 KiB discard with inaccessible backing memory; real-time paths forbid IDF bulk reset')

# Test the production gate policy too: a startup optimization must not silently
# lower the recovery reserve, or wait forever on a small fallback allocation.
source = (ROOT / 'main/livelab/output.c').read_text()
start = source.index('static size_t prebuffer_frames(')
brace = source.index('{', start)
end, depth = brace + 1, 1
while depth:
    depth += (source[end] == '{') - (source[end] == '}')
    end += 1
definitions = '\n'.join('#define ' + name + ' ' + re.search(
    r'^#define\s+' + name + r'\s+(\d+)', source, re.M)[1]
    for name in ['PREBUF_FRAMES', 'FRAME_BYTES', 'BLOCK', 'DLNA_START_PREBUF_MS', 'DLNA_RECOVER_PREBUF_MS'])
fixture = '#include <stdbool.h>\n#include "pcm_ring.h"\n' + definitions + '''
typedef enum {OUT_SRC_NONE, OUT_SRC_DLNA} out_src_t;
static pcm_ring_t s_pcm;
static int s_rate;
static bool s_recovering;
''' + source[start:end] + r'''
#include <assert.h>
int main(void) {
    const int rates[] = {44100, 48000, 96000};
    for (unsigned i = 0; i < 3; i++) {
        s_rate = rates[i];
        s_pcm.size = 96 * 1024 * 8 + 1;
        s_recovering = false;
        assert(prebuffer_frames(OUT_SRC_DLNA) == (size_t)s_rate / 2);
        s_recovering = true;
        size_t expected = (size_t)s_rate * 2;
        if (expected > 96 * 1024 - 192) expected = 96 * 1024 - 192;
        assert(prebuffer_frames(OUT_SRC_DLNA) == expected);
        s_pcm.size = 12 * 1024 * 8 + 1;
        assert(prebuffer_frames(OUT_SRC_DLNA) == 12 * 1024 - 192);
        assert(prebuffer_frames(OUT_SRC_NONE) == 4096);
    }
    return 0;
}
'''
with tempfile.TemporaryDirectory(prefix='airplay-pcm-gate-') as folder:
    p = Path(folder)
    (p / 'test.c').write_text(fixture)
    subprocess.run(['cc', '-O2', '-Wall', '-Wextra', '-Werror', '-fsanitize=undefined',
                    '-I', str(ROOT / 'main/livelab'), str(p / 'test.c'), '-o', str(p / 'test')], check=True)
    subprocess.run([str(p / 'test')], check=True)
print('PASS: 500 ms startup, 2 s recovery, high-rate/fallback caps and non-DLNA gate preserved')

#!/usr/bin/env python3
"""Exercise the production DMA callbacks on host buffers, then decode their S/PDIF output."""
from pathlib import Path
import ctypes
import subprocess
import tempfile

import numpy as np
from test_sim import decode_spdif

ROOT = Path(__file__).resolve().parents[1]


def function(source, name):
    start = source.index("static ", source.index(name + "(") - 30)
    brace = source.index("{", start)
    end, depth = brace + 1, 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[start:end]


def main():
    source = (ROOT / "main/livelab/output.c").read_text()
    fixture = r'''
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#include <assert.h>
#include "spdif_enc.h"
#define BLOCK 192
#define DMA_DESC 6
#define IRAM_ATTR
#define ANALOG (s_cur == 1)
typedef void *i2s_chan_handle_t;
typedef struct { void *dma_buf; size_t size; } i2s_event_data_t;
static int s_cur;
static uint64_t s_sent;
static int64_t s_sent_us;
static uint32_t s_dma_underruns;
static uint32_t s_isr_gap_max_us;
static uint32_t s_dma_quiet[2][BLOCK * 4];
static const uint32_t *s_dma_silence;
static int64_t model_time = 1;
static int64_t esp_timer_get_time(void) { return model_time; }
static uint32_t ring[DMA_DESC][BLOCK * 4];
static unsigned writes;
static void hw_write(const void *buf, size_t len) {
    assert(len == (ANALOG ? BLOCK * 8 : BLOCK * 16));
    memcpy(ring[writes++ % DMA_DESC], buf, len);
}
'''
    fixture += '\n'.join(function(source, name) for name in
                         ['prepare_dma_silence', 'on_sent', 'on_send_overflow'])
    # Exercise the actual hardware flush branch against a ring full of old music.
    flush = source.split('if (s_flush_req) {', 1)[1].split('#if !CONFIG_LIVELAB_SIM', 1)[1].split('#endif', 1)[0]
    fixture += '\nstatic void flush_ring(void) { int32_t pcm[BLOCK * 2];\n' + flush + '\n}\n'
    fixture += r'''
void model_reset(void) {
    s_cur = 0; s_sent = 0; s_sent_us = 1; s_isr_gap_max_us = 0; s_dma_underruns = 0;
    prepare_dma_silence(48000, 24);
}
void model_complete(void *buffer, int64_t now) {
    model_time = now;
    i2s_event_data_t e = {.dma_buf = buffer, .size = BLOCK * 16};
    on_sent(NULL, &e, NULL);
}
uint32_t model_max_gap(void) { return s_isr_gap_max_us; }
'''
    fixture += r'''
int main(int argc, char **argv) {
    assert(argc == 4);
    int rate = atoi(argv[1]), bits = atoi(argv[2]);
    s_cur = atoi(argv[3]);
    prepare_dma_silence(44100, 16);
    const uint32_t *previous = s_dma_silence;
    uint32_t snapshot[BLOCK * 4];
    memcpy(snapshot, previous, sizeof snapshot);
    prepare_dma_silence(rate, bits);
    assert(previous != s_dma_silence);
    assert(!memcmp(previous, snapshot, sizeof snapshot));
    memset(ring, 0x55, sizeof ring);
    flush_ring();
    assert(writes > DMA_DESC);  /* includes the descriptor that was already in flight */
    for (unsigned b = 0; b < DMA_DESC; b++) {
        if (ANALOG) {
            for (unsigned i = 0; i < BLOCK * 8; i++) assert(((uint8_t *)ring[b])[i] == 0);
        } else assert(!memcmp(ring[b], s_dma_silence, sizeof ring[b]));
    }
    uint32_t dma[BLOCK * 4];
    memset(dma, 0x55, sizeof dma);  /* stale non-silent audio from the previous DMA cycle */
    i2s_event_data_t event = { .dma_buf = dma, .size = ANALOG ? sizeof dma / 2 : sizeof dma };
    on_sent(NULL, &event, NULL);
    on_send_overflow(NULL, &event, NULL);
    assert(s_dma_underruns == 1 && s_sent == BLOCK);
    if (ANALOG) {
        for (size_t i = 0; i < event.size; i++) assert(((uint8_t *)dma)[i] == 0);
        for (size_t i = event.size; i < sizeof dma; i++) assert(((uint8_t *)dma)[i] == 0x55);
        fwrite(dma, 1, event.size, stdout);
    } else {
        assert(!memcmp(dma, s_dma_silence, sizeof dma));
        fwrite(dma, 1, sizeof dma, stdout);
        on_sent(NULL, &event, NULL);  /* writer did not run: replay is still valid digital silence */
        assert(!memcmp(dma, s_dma_silence, sizeof dma));
        fwrite(dma, 1, sizeof dma, stdout);
    }
    return 0;
}
'''
    with tempfile.TemporaryDirectory(prefix='airplay-dma-') as folder:
        path = Path(folder)
        (path / 'test.c').write_text(fixture)
        subprocess.run(['cc', '-O2', '-Wall', '-Wextra', '-Werror', '-Wno-unused-parameter',
                        '-fsanitize=undefined', '-I', str(ROOT / 'main/livelab'),
                        str(path / 'test.c'), str(ROOT / 'main/livelab/spdif_enc.c'),
                        '-o', str(path / 'test')], check=True)
        for rate, bits in [(44100, 16), (48000, 24), (96000, 24)]:
            raw = subprocess.run([str(path / 'test'), str(rate), str(bits), '0'],
                                 capture_output=True, check=True).stdout
            samples, blocks, errors = decode_spdif(raw)
            assert errors == 0 and np.count_nonzero(samples) == 0
            assert len(blocks) == 2
            assert all(b[3] == {44100: 0, 48000: 2, 96000: 10}[rate] for b in blocks)
            assert all(b[4] == (0x0B if bits == 24 else 0x02) for b in blocks)
            print(f'PASS: DMA starvation -> valid silent S/PDIF, {rate} Hz / {bits} bit')
        raw = subprocess.run([str(path / 'test'), '44100', '16', '1'],
                             capture_output=True, check=True).stdout
        assert raw and not any(raw)
        print('PASS: analog DMA starvation -> zeros, adjacent memory preserved')
        # Independent decoder validates the optimized encoder on arbitrary music,
        # including block boundaries split across calls and signed 24-bit edges.
        libpath = path / 'encoder.so'
        subprocess.run(['cc', '-O2', '-shared', '-fPIC',
                        str(ROOT / 'main/livelab/spdif_enc.c'), '-o', str(libpath)], check=True)
        lib = ctypes.CDLL(str(libpath))

        class Encoder(ctypes.Structure):
            _fields_ = [('cs', ctypes.c_uint8 * 24), ('frame', ctypes.c_int)]

        pcm = np.random.default_rng(49).integers(-(1 << 23), 1 << 23, size=(192 * 40, 2), dtype=np.int32)
        pcm[:4] = [[0, -1], [-(1 << 23), (1 << 23) - 1], [0x555555, -0x555555], [1, -2]]
        for rate, bits, code in [(44100, 16, 0), (48000, 24, 2), (88200, 24, 8), (96000, 24, 10)]:
            ctx = Encoder()
            lib.spdif_enc_init(ctypes.byref(ctx), rate, bits)
            encoded = np.empty((len(pcm), 4), dtype=np.uint32)
            for start in range(0, len(pcm), 137):
                count = min(137, len(pcm) - start)
                lib.spdif_enc_frames(ctypes.byref(ctx), ctypes.c_void_p(pcm[start:].ctypes.data),
                                     count, ctypes.c_void_p(encoded[start:].ctypes.data))
            samples, blocks, errors = decode_spdif(encoded.tobytes())
            assert errors == 0 and np.array_equal(samples, pcm)
            assert len(blocks) == 40 and all(b[3] == code for b in blocks)
            assert all(b[4] == (0x02 if bits == 16 else 0x0B) for b in blocks)
            print(f'PASS: randomized PCM + split blocks round-trip, {rate} Hz / {bits} bit')
        # Deterministic virtual DMA: consumption proceeds every 4 ms even when
        # the CPU cannot deliver interrupts. Run the real production callbacks.
        model_path = path / 'dma_model.so'
        subprocess.run(['cc', '-O2', '-shared', '-fPIC', '-I', str(ROOT / 'main/livelab'),
                        str(path / 'test.c'), str(ROOT / 'main/livelab/spdif_enc.c'),
                        '-o', str(model_path)], check=True)
        model = ctypes.CDLL(str(model_path))
        model.model_complete.argtypes = [ctypes.c_void_p, ctypes.c_int64]
        model.model_max_gap.restype = ctypes.c_uint32
        ctx = Encoder()
        lib.spdif_enc_init(ctypes.byref(ctx), 48000, 24)
        music = np.empty((6, 192, 4), dtype=np.uint32)
        lib.spdif_enc_frames(ctypes.byref(ctx), ctypes.c_void_p(pcm.ctypes.data),
                             6 * 192, ctypes.c_void_p(music.ctypes.data))

        def run_dma(mask_interrupts):
            model.model_reset()
            descriptors = music.copy()
            played = []
            for tick in range(50):
                descriptor = descriptors[tick % 6]
                played.append(descriptor.tobytes())  # hardware runs before CPU notification
                # No writer for this run. Interrupt masking coalesces completions:
                # only the current descriptor gets a callback when CPU recovers.
                if not mask_interrupts or tick >= 43:
                    model.model_complete(ctypes.c_void_p(descriptor.ctypes.data), 1 + (tick + 1) * 4000)
            samples, _, errors = decode_spdif(b''.join(played))
            assert errors == 0, 'virtual DMA produced invalid S/PDIF'
            return samples, model.model_max_gap()

        played, gap = run_dma(False)
        assert np.array_equal(played[:6 * 192], pcm[:6 * 192])
        assert not np.any(played[6 * 192:]) and gap == 4000
        print('PASS: virtual DMA keeps running while writer stalls; IRQ fallback prevents replay')
        played, gap = run_dma(True)
        assert np.array_equal(played[:6 * 192], played[6 * 192:12 * 192])
        assert gap >= 172000
        print('PASS: negative control reproduces old-audio replay during 172 ms IRQ blackout')


if __name__ == '__main__':
    main()

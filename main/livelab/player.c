#include "player.h"
#include <stdatomic.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "dr_flac.h"
#include "dr_mp3.h"
#include "dr_wav.h"
#include "esp_heap_caps.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/idf_additions.h"
#include "freertos/event_groups.h"
#include "freertos/semphr.h"
#include "freertos/stream_buffer.h"
#include "freertos/task.h"
#include "netstream.h"
#include "m4a.h"
#include "output.h"
#include "livelab.h"

#define TAG "player"
#define NET_BUF (1024 * 1024)   // compressed reserve; 512 KiB moved to decoded PCM, preserving the combined PSRAM budget
#define CHUNK 1024              // frames per decode call
#define HEAD_CACHE (64 * 1024)  // file-head cache: metadata (incl. seek table) is almost always in here
#define HIST_WINDOW (32 * 1024) // read-back window over recently downloaded data: dr_flac steps back a few KB when seeking

// ---- Adaptive prebuffering (design and rationale: docs/features/livelab-buffering.md) ----
// Start playing once this many seconds of playable audio are buffered. 3 s: at the ~1 Mbps a
// throttling source delivers, filling takes ~2.5 s and the buffer then covers a typical source
// reconnect (~0.5 s retry pause + a fresh request, seen in the field) two to three times over;
// filling the whole 1.5 MiB there would take ~11 s, far too slow to start. Tunable.
#define PREBUF_START_S 3.0
// After an underrun, accumulate this many playable seconds before resuming. The gap is already
// audible, so the goal is a quick, sustained recovery rather than depth: 2 s still rides out a
// reconnect with margin, and the compressed buffer keeps filling while we wait. Tunable.
#define PREBUF_UNDERRUN_S 2.0
// Hard bound on any single prebuffer wait: without it a wedged connection would stall the
// decoder forever. The HTTP task classifies its own failures within ~10 s (its read timeout).
#define PREBUF_TIMEOUT_MS 30000

// ---- HTTP retry policy ----
#define HTTP_MAX_FAILS 10             // consecutive failures without real progress → error
#define HTTP_PROGRESS_BYTES (64 * 1024)  // receiving this much resets the failure counter
#define HTTP_BACKOFF_BASE_MS 500      // doubles per consecutive failure after the first
#define HTTP_BACKOFF_MAX_MS 5000
#define HTTP_TIMEOUT_MS 3000          // socket read/connect timeout: bounds any single blocked read, hence a Stop waits at most ~3 s.
                                      // A source that pauses longer than this is treated as a stall and resumed by Range, which is
                                      // correct anyway; sustained sources well below ~21 kB/s would churn reconnects (documented)

// ---------- Shared state ----------
static SemaphoreHandle_t s_mx;             // protects the strings and metadata below
static char *s_uri;
static char s_title[128], s_artist[128], s_album[128], s_art[300], s_host[64], s_error[96];
static char s_codec[8];
static volatile int s_rate, s_bits, s_ch;
static volatile int64_t s_total_frames;    // 0 = unknown
static volatile int64_t s_base_frame;      // start frame at flush (position after a seek)
static _Atomic(const char *) s_state = "NO_MEDIA_PRESENT";
static atomic_bool s_finished;            // natural end: the current URI must be submitted again before Play
static volatile double s_resume_sec;       // playback position before reboot: next Play starts here
static volatile bool s_restored;           // "paused" restored after reboot: the decoder isn't actually running, Play must start from scratch
static volatile int64_t s_play_us;         // time Play was received, for measuring start-up latency
static volatile int s_start_ms = -1;
static volatile int64_t s_hdr_us, s_ready_us;  // start-up phases: time response headers arrived / file header parsed
static volatile int64_t s_ready_bytes;          // bytes read while parsing the file header
static volatile int64_t s_dec_busy_us;    // accumulated time spent decoding
// MP3 duration estimate: uses the decoder's own "decoded frames / bytes read" ratio (playback lags decoding, don't mix them)
static volatile int64_t s_dec_frame;      // decoder's current absolute frame position
static volatile int64_t s_est_f0, s_est_c0; // estimation baseline (start of decoding or after a seek)

// ---- Buffering state and metrics (reset boundaries in the doc) ----
static volatile bool s_buffering;      // decoder waiting for a prebuffer target → TRANSITIONING
static volatile int s_buf_target_ms;   // current prebuffer target (0 = not buffering)
static volatile bool s_http_failed;    // download hit a permanent failure (details in s_error)
static volatile int s_pcm_min_ms, s_net_min_kb;  // buffer watermarks since the last Play/seek
static volatile int64_t s_net_wait_us, s_buf_wait_us;  // HTTP: socket wait / backpressure wait
static int64_t s_last_seen_underruns;  // underrun blocks last seen by the decoder (delta detect)
static char s_etag[96];                // session validator: the strong ETag of the response that started this resource
static char s_resp_etag[96];           // raw ETag of the latest response (kept separate: a resume must be checked, not overwritten)
                                       // same size as the session validator: adoption never truncates
static bool s_resp_etag_weak;          // latest response ETag is a weak validator (W/): unusable for If-Range or comparison
static bool s_resp_etag_trunc;         // latest response ETag too long to store: never send or compare a truncated one

// ---------- HTTP download task ----------
static StreamBufferHandle_t s_net;
static StaticStreamBuffer_t s_net_struct;
static SemaphoreHandle_t s_http_start, s_http_idle;  // idle can be taken = download task is idle
static volatile int64_t s_http_off;
static volatile bool s_http_abort, s_http_eof;
static volatile int64_t s_size = -1, s_downloaded;
static char s_ctype[48];
static char s_crange[64];                // raw Content-Range of THIS response, reset before every request
static size_t s_net_cap;                 // usable capacity of s_net (stream buffers hold size-1)
static EventGroupHandle_t s_ev;
#define EV_HDR BIT0      // response headers received (file size, type)
#define EV_DEC_IDLE BIT1 // decode task idle

static esp_err_t http_ev(esp_http_client_event_t *e)
{
    if (e->event_id != HTTP_EVENT_ON_HEADER) return ESP_OK;
    if (!strcasecmp(e->header_key, "Content-Range")) {
        // Raw copy; the http task validates it before accepting any byte of this response
        strlcpy(s_crange, e->header_value, sizeof s_crange);
    } else if (!strcasecmp(e->header_key, "Content-Type")) {
        strlcpy(s_ctype, e->header_value, sizeof s_ctype);
    } else if (!strcasecmp(e->header_key, "ETag")) {
        // Observed, never adopted directly: the response validator is compared against the
        // session validator before bytes are accepted. A weak or over-long ETag is marked
        // unusable rather than truncated (a truncated string must never be sent as If-Range).
        s_resp_etag_weak = s_resp_etag_trunc = false;
        s_resp_etag[0] = 0;
        size_t el = strlen(e->header_value);
        if (!strncmp(e->header_value, "W/", 2)) {
            s_resp_etag_weak = true;
        } else if (el >= sizeof s_resp_etag) {
            s_resp_etag_trunc = true;
            ESP_LOGW(TAG, "Source ETag too long to validate (%u bytes), ignoring it", (unsigned)el);
        } else if (el < 2 || e->header_value[0] != '"' || e->header_value[el - 1] != '"') {
            // not an RFC 7232 opaque-tag (quoted string): unusable as a validator, never sent
            s_resp_etag_trunc = true;
            ESP_LOGW(TAG, "Source ETag is not a quoted strong validator, ignoring it");
        } else {
            strlcpy(s_resp_etag, e->header_value, sizeof s_resp_etag);
        }
    }
    return ESP_OK;
}

// Strictly parse a Content-Range header: "bytes START-END/TOTAL" (206) or "bytes */TOTAL"
// (the 416 form). Only digits with the exact byte-range spelling are accepted; END must be
// >= START; TOTAL is -1 for "*". Returns false on anything else (missing header, garbage).
// Parse a run of decimal digits only (no sign, no spaces inside): rejects "+5", "-5" and any
// value that would overflow int64_t; advances *p past the digits it consumed
static bool parse_range_num(const char **p, int64_t *out)
{
    if (**p < '0' || **p > '9') return false;
    int64_t v = 0;
    while (**p >= '0' && **p <= '9') {
        int d = **p - '0';
        if (v > (INT64_MAX - d) / 10) return false;  // would overflow
        v = v * 10 + d;
        (*p)++;
    }
    *out = v;
    return true;
}

static bool parse_content_range(const char *v, int64_t *start, int64_t *end, int64_t *total)
{
    *start = *end = *total = -1;
    if (!v) return false;
    const char *p = v;
    while (*p == ' ') p++;
    if (strncmp(p, "bytes", 5)) return false;
    p += 5;
    while (*p == ' ') p++;
    if (*p == '*') {
        p++;
    } else {
        if (!parse_range_num(&p, start)) return false;
        while (*p == ' ') p++;
        if (*p != '-') return false;
        p++;
        while (*p == ' ') p++;
        if (!parse_range_num(&p, end)) return false;
        if (*end < *start) return false;
    }
    while (*p == ' ') p++;
    if (*p != '/') return false;
    p++;
    while (*p == ' ') p++;
    if (*p == '*') {
        p++;
    } else {
        if (!parse_range_num(&p, total)) return false;
    }
    while (*p == ' ') p++;
    return *p == 0;  // nothing but the well-formed range may follow
}

static void http_set_error(const char *fmt, ...)
{
    char msg[160];  // room for the formatted detail; s_error itself stays a compact UI string
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(msg, sizeof msg, fmt, ap);
    va_end(ap);
    xSemaphoreTake(s_mx, portMAX_DELAY);
    strlcpy(s_error, msg, sizeof s_error);
    xSemaphoreGive(s_mx);
    ESP_LOGE(TAG, "%s", msg);
}

// Download loop. Reads are classified per ESP-IDF 6.1 semantics (esp_http_client_read):
//   r > 0              data;
//   r == 0             clean end of body (connection closed after the last byte, or chunked end);
//   r == -EAGAIN       read timeout, transport still alive → transient;
//   r < 0              connection lost / closed early → transient, resume with a Range request.
// Permanent failures (4xx other than 429, refused resumes, mismatched Content-Range) stop the
// download with an error; transient ones resume immediately the first time and then back off,
// with the budget reset only by real progress (HTTP_PROGRESS_BYTES), not by a few stray bytes.
static void http_task(void *arg)
{
    static uint8_t buf[4096];
    while (1) {
        xSemaphoreTake(s_http_start, portMAX_DELAY);
        int64_t off = s_http_off;
        int fails = 0;                // transient failures since the last real progress
        int64_t last_progress = off;  // offset at the previous failure, to measure progress since
        bool done = false;
        while (!s_http_abort && !done) {
            // Every response is validated on its own headers: never let a previous response's
            // Content-Range or ETag stand in for a missing one
            s_crange[0] = 0;
            s_resp_etag[0] = 0;
            s_resp_etag_weak = s_resp_etag_trunc = false;
            xSemaphoreTake(s_mx, portMAX_DELAY);
            esp_http_client_config_t c = {.url = s_uri, .event_handler = http_ev, .timeout_ms = HTTP_TIMEOUT_MS, .buffer_size = 4096};
            esp_http_client_handle_t cl = s_uri && *s_uri ? esp_http_client_init(&c) : NULL;
            xSemaphoreGive(s_mx);
            char range[48], detail[112] = "";
            snprintf(range, sizeof range, "bytes=%lld-", (long long)off);
            int status = 0;
            int64_t clen = -1;        // declared body length, -1 = none (chunked or absent)
            bool chunked = false;     // no declared length: the end is the message end (terminating chunk)
            if (cl) {
                esp_http_client_set_header(cl, "Range", range);
                if (off > 0 && s_etag[0]) esp_http_client_set_header(cl, "If-Range", s_etag);
                if (esp_http_client_open(cl, 0) == ESP_OK) {
                    int64_t hdr = esp_http_client_fetch_headers(cl);
                    if (hdr < 0) {
                        status = 0;  // header fetch failed: nothing about this response is known
                        snprintf(detail, sizeof detail, hdr == -ESP_ERR_HTTP_EAGAIN ? "source sent no headers in %d s"
                                                                                    : "header fetch failed",
                                 HTTP_TIMEOUT_MS / 1000);
                    }
                    else {
                        status = esp_http_client_get_status_code(cl);
                        // fetch_headers returns 0 for a chunked/no-Content-Length response and the
                        // declared length otherwise; never compare that 0 against a Content-Range
                        chunked = esp_http_client_is_chunked_response(cl);
                        clen = chunked || hdr <= 0 ? -1 : hdr;
                    }
                } else {
                    snprintf(detail, sizeof detail, "connect failed (errno %d)", errno);
                }
            } else {
                snprintf(detail, sizeof detail, "no URI or out of memory for the HTTP client");
            }
            // ---- classify the response; nothing is accepted before identity and range check out ----
            bool body_ok = false, permanent = false;
            int64_t attempt_len = -1;  // bytes this response declared for us, -1 = unbounded/chunked
            if (status == 206) {
                int64_t start = -1, end = -1, total = -1;
                if (!parse_content_range(s_crange, &start, &end, &total) || start != off || end < start) {
                    permanent = true;  // a wrong start would splice bytes at the wrong position
                    snprintf(detail, sizeof detail, "HTTP 206 Content-Range \"%.40s\", wanted start %lld",
                             s_crange[0] ? s_crange : "missing", (long long)off);
                } else if (s_size >= 0 && total >= 0 && total != s_size) {
                    permanent = true;  // the resource we are resuming is not the one we started
                    snprintf(detail, sizeof detail, "HTTP 206 reports total %lld, started with %lld",
                             (long long)total, (long long)s_size);
                } else if (s_etag[0] && s_resp_etag_trunc) {
                    permanent = true;  // cannot verify the resource is still the same one
                    snprintf(detail, sizeof detail, "HTTP 206 ETag too long to verify against the session validator");
                } else if (s_etag[0] && !s_resp_etag_weak && s_resp_etag[0] && strcmp(s_resp_etag, s_etag)) {
                    permanent = true;  // same range, different strong ETag: changed resource, never splice
                    snprintf(detail, sizeof detail, "HTTP 206 ETag %.40s differs from the session validator", s_resp_etag);
                } else if (total >= 0 && end >= total) {
                    permanent = true;  // the range reaches past the resource it declares
                    snprintf(detail, sizeof detail, "HTTP 206 range end %lld is not below the total %lld",
                             (long long)end, (long long)total);
                } else if (end - start > INT64_MAX - 1) {
                    permanent = true;  // the span itself would overflow
                    snprintf(detail, sizeof detail, "HTTP 206 range span overflows");
                } else if (!chunked && clen >= 0 && clen != end - start + 1) {
                    permanent = true;  // the declared range and the body length disagree (a chunked
                                       // response has no Content-Length to compare against)
                    snprintf(detail, sizeof detail, "HTTP 206 range is %lld bytes but Content-Length says %lld",
                             (long long)(end - start + 1), (long long)clen);
                } else {
                    if (s_size < 0 && total >= 0) s_size = total;
                    attempt_len = end - start + 1;
                    body_ok = true;
                }
            } else if (status == 200) {
                if (off == 0) {  // first request: a server without Range support answers 200 for the whole body
                    if (s_size < 0 && clen > 0) s_size = clen;
                    attempt_len = clen;  // -1 for chunked/no length: bounded by the message end instead
                    body_ok = true;
                } else {
                    permanent = true;  // 200 starts at byte 0: appending it at `off` would corrupt the stream
                    snprintf(detail, sizeof detail, "HTTP 200 (full body) for a resume at %lld", (long long)off);
                }
            } else if (status == 416) {
                int64_t start = -1, end = -1, total = -1;
                if (parse_content_range(s_crange, &start, &end, &total) && start < 0 && s_size >= 0 && total == s_size && off >= s_size)
                    done = true;  // resuming at/past the end of the size we already knew: simply finished
                else {
                    permanent = true;
                    snprintf(detail, sizeof detail, "HTTP 416 (%s)", s_crange[0] ? s_crange : "no Content-Range");
                }
            } else if (status == 401 || status == 403 || status == 404 || status == 410 ||
                       (status >= 400 && status < 500 && status != 429)) {
                permanent = true;  // client error: retrying unchanged will not help (429 stays transient)
                snprintf(detail, sizeof detail, "HTTP %d", status);
            } else if (status >= 500) {
                snprintf(detail, sizeof detail, "HTTP %d (server error)", status);  // transient
            } else if (status == 0) {
                snprintf(detail, sizeof detail, "no response headers (%s)", detail[0] ? detail : "connection failed");
            }
            if (body_ok) {
                xEventGroupSetBits(s_ev, EV_HDR);
                // Session validator: adopted only from the response that starts the resource,
                // strong and fully storable; later responses are checked against it, never copied
                if (off == 0 && !s_etag[0] && !s_resp_etag_weak && !s_resp_etag_trunc && s_resp_etag[0])
                    strlcpy(s_etag, s_resp_etag, sizeof s_etag);
                int64_t got = 0;  // bytes received of this response, never beyond the declared range
                bool overrun = false;
                while (!s_http_abort && !overrun) {
                    size_t want_read = sizeof buf;
                    if (attempt_len >= 0 && attempt_len - got < (int64_t)want_read)
                        want_read = attempt_len - got;  // a server must not push us past its declared range
                    if (want_read == 0 && chunked) {
                        // All declared bytes are in, but a chunked response only ends at its
                        // terminating chunk: keep reading (1 byte at a time) until the message
                        // completes; any further data byte is the server overrunning its own range
                        if (esp_http_client_is_complete_data_received(cl)) {
                            if (s_size < 0 || off >= s_size) done = true;
                            break;
                        }
                        want_read = 1;
                    } else if (want_read == 0) {
                        if (s_size < 0 || off >= s_size) done = true;  // declared range ends the file
                        break;  // otherwise a bounded range: request the next one from `off`
                    }
                    int64_t t0 = esp_timer_get_time();
                    int r = esp_http_client_read(cl, (char *)buf, (int)want_read);
                    int64_t dt = esp_timer_get_time() - t0;
                    if (r != 0) s_net_wait_us += dt;  // the call blocked on the network (metric, see the doc)
                    if (r > 0) {
                        int64_t room = attempt_len < 0 ? r : attempt_len - got;
                        if (room < r) overrun = true;  // refuse the excess: never splice past the declaration
                        int64_t keep = r < room ? r : room;
                        if (keep > 0) {
                            for (int w = 0; w < keep && !s_http_abort;) {
                                int64_t b0 = esp_timer_get_time();
                                w += xStreamBufferSend(s_net, buf + w, keep - w, pdMS_TO_TICKS(100));
                                s_buf_wait_us += esp_timer_get_time() - b0;  // backpressure: the decoder is behind
                            }
                            off += keep;
                            s_downloaded += keep;
                        }
                        got += r;
                        if (overrun)
                            snprintf(detail, sizeof detail, "server sent %lld bytes beyond its declared range",
                                     (long long)(got - attempt_len));
                    } else if (r == 0) {
                        // Clean transport end: a real EOF only when the response is complete — the
                        // declared length reached, and for a chunked body also the terminating chunk
                        bool complete = attempt_len < 0 ? esp_http_client_is_complete_data_received(cl)
                                                        : got >= attempt_len && (!chunked || esp_http_client_is_complete_data_received(cl));
                        if (complete) {
                            if (s_size < 0 || off >= s_size) done = true;
                            break;  // bounded range complete: request the next one
                        }
                        snprintf(detail, sizeof detail, "connection closed early at %lld (response incomplete)", (long long)off);
                        break;  // truncated chunk or early close: transient
                    } else if (r == -ESP_ERR_HTTP_EAGAIN) {
                        snprintf(detail, sizeof detail, "read timeout (no data for %d s)", HTTP_TIMEOUT_MS / 1000);
                        break;
                    } else {
                        snprintf(detail, sizeof detail, "read error (errno %d)", errno);
                        break;
                    }
                }
                if (overrun) permanent = true;
            } else if (status > 0) {
                ESP_LOGW(TAG, "HTTP %d (Range %s)", status, range);
                if (detail[0]) ESP_LOGW(TAG, "  %s", detail);
            }
            if (cl) {
                esp_http_client_close(cl);
                esp_http_client_cleanup(cl);
            }
            if (s_http_abort || done) break;
            if (permanent) {
                http_set_error("Download failed: %s", detail);
                s_http_failed = true;
                xEventGroupSetBits(s_ev, EV_HDR);  // wake a parser still waiting for the headers
                break;
            }
            // ---- transient failure: resume from `off`, bounded backoff, progress-based budget ----
            if (off - last_progress >= HTTP_PROGRESS_BYTES) {
                fails = 0;  // real progress since the last failure: the budget starts over
                last_progress = off;
            }
            if (++fails > HTTP_MAX_FAILS) {
                http_set_error("Download stalled: %d failures near offset %lld (last: %s)", fails, (long long)off, detail);
                s_http_failed = true;
                break;
            }
            int delay = 0;  // first transient resumes immediately, then 500 ms doubling, capped
            if (fails > 1) {
                delay = HTTP_BACKOFF_BASE_MS << (fails - 2);  // fails ≤ HTTP_MAX_FAILS, no overflow
                if (delay > HTTP_BACKOFF_MAX_MS) delay = HTTP_BACKOFF_MAX_MS;
            }
            ESP_LOGW(TAG, "Connection lost at %lld bytes (%s), resuming in %d ms (attempt %d)",
                     (long long)off, detail[0] ? detail : "unknown", delay, fails);
            for (int waited = 0; waited < delay && !s_http_abort; waited += 50)
                vTaskDelay(pdMS_TO_TICKS(50));  // the backoff is cancellable, like everything else
        }
        s_http_eof = done;  // only a genuinely completed response means "no more will come";
                            // a transient or aborted attempt must not end a buffering wait
        xSemaphoreGive(s_http_idle);
    }
}

// Stop the download task and take the idle token: while s_http_idle is held, only the holder
// may configure the download. One blocked read can hold the task up to HTTP_TIMEOUT_MS, so a
// wait of timeout + margin proves idle-or-wedged; the caller decides which.
static bool http_stop_take(void)
{
    s_http_abort = true;
    return xSemaphoreTake(s_http_idle, pdMS_TO_TICKS(HTTP_TIMEOUT_MS + 2000)) == pdTRUE;
}

// End-of-cycle stop from the decode task: stop, and clear the abort flag only while holding the
// idle token (the task is parked on s_http_start, so nothing can observe a half-cleared state)
static bool http_stop(void)
{
    if (!http_stop_take()) return false;
    s_http_abort = false;
    xSemaphoreGive(s_http_idle);
    return true;
}

// netstream restart callback: stop any in-flight download and start a new one at `off`
static void http_restart(void *ctx, int64_t off)
{
    if (!http_stop_take()) {
        ESP_LOGE(TAG, "http_restart: download task wedged, not starting a new download");
        return;  // net_get sees no data; the decoder ends the track with an error or EOF
    }
    s_http_abort = false;  // cleared only under idle ownership, never while a download runs
    // IDF reset scrubs the entire PSRAM allocation with interrupts masked when
    // assertions are enabled. Both transport endpoints are quiescent here;
    // discard via bounded reads instead, with interrupts and playback enabled.
    static uint8_t discard[1024];
    while (xStreamBufferReceive(s_net, discard, sizeof discard, 0)) {}
    s_http_eof = false;
    s_http_failed = false;  // a fresh download attempt also gets a fresh chance
    s_http_off = off;
    xSemaphoreGive(s_http_start);
}

// ---------- Decode task ----------
static volatile bool s_dec_abort;
static volatile bool s_dec_break;  // make the decoder return to its main loop ASAP (stop or seek): interrupts a write waiting for buffer space
static volatile int64_t s_seek_us; // start time of the latest seek, for measuring seek-to-audio latency
static volatile int64_t s_seek_frame = -1;
static netstream_t s_ns;

static volatile bool s_dec_ready;  // decoder initialised successfully (reading too much before that means the format is wrong)

static size_t net_recv(void *ctx, uint8_t *buf, size_t n)
{
    if (!s_dec_ready && s_ns.consumed > 2 * 1024 * 1024) return 0;  // 2 MB read and still no format: treat as EOF so init fails
    while (!s_dec_abort) {
        size_t r = xStreamBufferReceive(s_net, buf, n, pdMS_TO_TICKS(50));
        if (r) return r;
        if (xStreamBufferBytesAvailable(s_net) > 0) continue;
        if (s_http_eof) return 0;     // clean end of the resource
        if (s_http_failed) return 0;  // the download gave up (why is in s_error): end the read so
                                      // the track ends with that error instead of blocking forever
    }
    return 0;
}

static size_t rd_cb(void *u, void *b, size_t n) { return ns_read(&s_ns, b, n); }
static drflac_bool32 flac_seek_cb(void *u, int o, drflac_seek_origin g)
{
    return ns_seek(&s_ns, o, g == DRFLAC_SEEK_SET ? NS_SEEK_SET : g == DRFLAC_SEEK_CUR ? NS_SEEK_CUR : NS_SEEK_END);
}
static drflac_bool32 flac_tell_cb(void *u, drflac_int64 *p) { int64_t x; ns_tell(&s_ns, &x); *p = x; return DRFLAC_TRUE; }
static drmp3_bool32 mp3_seek_cb(void *u, int o, drmp3_seek_origin g)
{
    return ns_seek(&s_ns, o, g == DRMP3_SEEK_SET ? NS_SEEK_SET : g == DRMP3_SEEK_CUR ? NS_SEEK_CUR : NS_SEEK_END);
}
static drmp3_bool32 mp3_tell_cb(void *u, drmp3_int64 *p) { int64_t x; ns_tell(&s_ns, &x); *p = x; return DRMP3_TRUE; }
static drwav_bool32 wav_seek_cb(void *u, int o, drwav_seek_origin g)
{
    return ns_seek(&s_ns, o, g == DRWAV_SEEK_SET ? NS_SEEK_SET : g == DRWAV_SEEK_CUR ? NS_SEEK_CUR : NS_SEEK_END);
}
static drwav_bool32 wav_tell_cb(void *u, drwav_int64 *p) { int64_t x; ns_tell(&s_ns, &x); *p = x; return DRWAV_TRUE; }

static void set_error(const char *msg)
{
    if (s_dec_abort) return;  // truncated data read when interrupted by a track change / stop, not a real error
    xSemaphoreTake(s_mx, portMAX_DELAY);
    strlcpy(s_error, msg, sizeof s_error);
    xSemaphoreGive(s_mx);
    ESP_LOGE(TAG, "%s", msg);
}

// ---------- Adaptive prebuffer ----------

// Bytes of compressed audio per second for the current track, to convert a playable-seconds
// prebuffer target into bytes. Exact when the container knows the duration (FLAC/WAV/M4A give the
// frame count and the file size), live-estimated for MP3 from the decoder's frames/bytes ratio,
// otherwise a documented worst-case fallback (docs/features/livelab-buffering.md).
static int stream_bytes_per_sec(void)
{
    if (s_total_frames > 0 && s_size > 0) return (int)(s_size * s_rate / s_total_frames);
    if (!strcmp(s_codec, "WAV")) return s_rate * s_ch * (s_bits / 8);
    if (!strcmp(s_codec, "MP3")) {
        int64_t df = s_dec_frame - s_est_f0, dc = s_ns.consumed - s_est_c0;
        if (df > s_rate && dc > 0) return (int)(dc * s_rate / df);  // at least 1 s decoded: live rate
        return 40 * 1024;  // 320 kbit/s, the common served rate: for slower files we wait a bit longer, never below the real need
    }
    return 176 * 1024;  // uncompressed 44.1 kHz/16/stereo: worst case when the duration is unknown
}

// Wait until `target_s` seconds of playable audio sit in the compressed buffer. Used once after
// the format is parsed (the parse itself must never be gated: reading M4A metadata from the tail
// has to complete first) and again after every underrun. The output task keeps sending silence
// meanwhile, so the hardware clock never stops. Returns true when the target is met or the whole
// file is already downloaded (short files play out whatever they have); false when aborted, a
// seek arrived, or the download failed/timed out (the error is already set for those). A Pause
// received while waiting suspends the wait instead of cancelling it, so Play can resume
// buffering right where it stopped.
static bool prebuffer_wait(double target_s);  // defined right below the gate that calls it

// Outcome of the underrun gate below
typedef enum { GATE_PLAY, GATE_SEEK, GATE_STOP } gate_res_t;

// Underrun gate: when the output has produced new short blocks since the last check, mute it and
// wait for a fresh playable-seconds target before any further PCM is written, so the recovery
// holds instead of alternating between a few audible frames and gaps. The output measures the
// audible gap itself (the clock keeps running); GATE_SEEK means a seek cancelled the wait (the
// caller re-runs its seek branch, which flushes), GATE_STOP that the track must end.
static gate_res_t underrun_gate(void)
{
    uint32_t und = output_underruns();
    if (und == s_last_seen_underruns) return GATE_PLAY;
    s_last_seen_underruns = und;
    bool resumed = prebuffer_wait(PREBUF_UNDERRUN_S);
    if (!resumed) return s_seek_frame >= 0 ? GATE_SEEK : GATE_STOP;
    ESP_LOGW(TAG, "Underrun: compressed reserve ready; refilling PCM (gap %.0f ms so far)",
             output_gap_total_us() / 1000.0);
    return GATE_PLAY;
}

static bool prebuffer_wait(double target_s)
{
    int64_t want = (int64_t)(target_s * stream_bytes_per_sec());
    if (want > (int64_t)s_net_cap) want = s_net_cap;  // clamp to what the buffer can really hold (PSRAM fallback shrinks it)
    s_buffering = true;
    s_buf_target_ms = (int)(target_s * 1000);
    int64_t deadline = esp_timer_get_time() + (int64_t)PREBUF_TIMEOUT_MS * 1000;
    bool ok = false;
    while (!s_dec_abort && !s_dec_break && s_seek_frame < 0) {
        if (!strcmp((const char *)s_state, "PAUSED_PLAYBACK")) {
            // Paused mid-buffer: hold what is buffered, keep waiting for Play. The pause must not
            // consume the timeout budget (its duration is added back on resume)
            int64_t paused_at = esp_timer_get_time();
            while (!strcmp((const char *)s_state, "PAUSED_PLAYBACK") && !s_dec_abort && !s_dec_break && s_seek_frame < 0)
                vTaskDelay(pdMS_TO_TICKS(50));
            deadline += esp_timer_get_time() - paused_at;
            continue;
        }
        if (s_http_failed) break;  // the download gave up: s_error says why
        int64_t avail = xStreamBufferBytesAvailable(s_net);
        if (avail >= want) {
            ok = true;
            break;
        }
        if (s_http_eof) {  // nothing more will arrive: play out what we have
            ok = true;
            break;
        }
        if (esp_timer_get_time() > deadline) {
            set_error("Timed out waiting for buffered audio");
            break;
        }
        vTaskDelay(pdMS_TO_TICKS(50));
    }
    s_buffering = false;
    s_buf_target_ms = 0;
    return ok && !s_dec_abort && !s_dec_break && s_seek_frame < 0 && !s_http_failed;
}

// Convert n frames of ch-channel int32 (full-scale 32 bit) in place to stereo 24 bit
static void to_stereo24(int32_t *b, int n, int ch)
{
    for (int i = 0; i < n; i++) {
        int32_t l = b[i * ch] >> 8, r = (ch > 1 ? b[i * ch + 1] : b[i * ch]) >> 8;
        b[2 * i] = l;
        b[2 * i + 1] = r;
    }
}

static void play_track(void)
{
    static uint8_t *head_cache, *hist;
    if (!head_cache) head_cache = heap_caps_malloc(HEAD_CACHE, MALLOC_CAP_SPIRAM);
    if (!hist) hist = heap_caps_malloc(HIST_WINDOW, MALLOC_CAP_SPIRAM);
    s_ns = (netstream_t){.size = -1, .restart = http_restart, .recv = net_recv, .cache = head_cache,
                         .cache_cap = head_cache ? HEAD_CACHE : 0, .hist = hist, .hist_cap = hist ? HIST_WINDOW : 0};
    // (gate pauses on the control state, not a separate flag: a Pause racing with a Play must win)
    s_dec_ready = false;
    s_size = -1;
    s_downloaded = 0;
    s_ctype[0] = 0;
    s_crange[0] = 0;
    s_http_failed = false;
    output_reset_stalls();  // stall metrics are per track: they survive seeks, reset only here
    s_pcm_min_ms = s_net_min_kb = -1;
    s_net_wait_us = s_buf_wait_us = 0;
    xSemaphoreTake(s_mx, portMAX_DELAY);
    s_error[0] = 0;
    xSemaphoreGive(s_mx);
    xEventGroupClearBits(s_ev, EV_HDR);
    http_restart(NULL, 0);
    // Abort-aware wait for the response headers: a Stop must not leave the decoder stuck here
    for (int i = 0; i < 300; i++) {  // 300 × 50 ms = 15 s, as before
        if (xEventGroupGetBits(s_ev) & EV_HDR) break;
        if (s_dec_abort || s_dec_break) return;
        vTaskDelay(pdMS_TO_TICKS(50));
    }
    if (!(xEventGroupGetBits(s_ev) & EV_HDR)) {
        set_error("Timed out connecting to the audio source");
        return;
    }
    if (s_error[0]) return;
    s_hdr_us = esp_timer_get_time();
    s_ns.size = s_size;

    // Detect the format from the magic bytes at the start of the file, not Content-Type (NetEase's old storage labels FLAC as audio/mpeg)
    uint8_t h[12] = {0};
    int hn = ns_peek(&s_ns, h, sizeof h);
    bool is_flac = hn >= 4 && !memcmp(h, "fLaC", 4);
    bool is_mp3 = hn >= 3 && (!memcmp(h, "ID3", 3) || (h[0] == 0xFF && (h[1] & 0xE0) == 0xE0));
    // Some NetEase tracks are WAV (also labelled audio/mpeg)
    bool is_wav = hn >= 12 && (!memcmp(h, "RIFF", 4) || !memcmp(h, "RF64", 4)) && !memcmp(h + 8, "WAVE", 4);
    bool is_m4a = hn >= 8 && !memcmp(h + 4, "ftyp", 4);  // some NetEase tracks only exist as M4A (AAC)
    if (!is_flac && !is_mp3 && !is_wav && !is_m4a) {
        char m[sizeof s_ctype + 80];  // big enough for the type and message, avoids truncation errors under -Os
        if (hn >= 4 && !memcmp(h, "OggS", 4)) snprintf(m, sizeof m, "Unsupported format: Ogg (%s)", s_ctype);
        else snprintf(m, sizeof m, "Unrecognised audio format (%s, starts with %02X %02X %02X %02X)", s_ctype, h[0], h[1], h[2], h[3]);
        set_error(m);
        return;
    }
    const char *kind = is_flac ? "FLAC" : is_wav ? "WAV" : is_m4a ? "M4A" : "MP3";
    if (is_mp3 != !!strstr(s_ctype, "mpeg")) ESP_LOGW(TAG, "Content-Type is %s, detected as %s from file content", s_ctype, kind);
    s_ns.allow_seek_end = !is_mp3;

    drflac *fl = NULL;
    drmp3 *mp = NULL;
    drwav *wv = NULL;
    m4a_t *m4 = NULL;
    int ch;
    if (is_m4a) {
        char m[96];
        m4 = m4a_open(&s_ns, m, sizeof m);
        if (!m4) { set_error(m); return; }
        int rate;
        int64_t total;
        m4a_info(m4, &rate, &ch, &total);
        s_rate = rate; s_bits = 16;
        s_total_frames = total;
        strcpy(s_codec, "AAC");
    } else if (is_wav) {
        wv = heap_caps_malloc(sizeof(drwav), MALLOC_CAP_8BIT);
        if (!wv || !drwav_init(wv, rd_cb, wav_seek_cb, wav_tell_cb, NULL, NULL)) {
            free(wv);
            set_error("Failed to parse WAV");
            return;
        }
        s_rate = wv->sampleRate; s_bits = wv->bitsPerSample; ch = wv->channels;
        s_total_frames = wv->totalPCMFrameCount;
        strcpy(s_codec, "WAV");
    } else if (!is_mp3) {
        fl = drflac_open(rd_cb, flac_seek_cb, flac_tell_cb, NULL, NULL);
        if (!fl) { set_error("Failed to parse FLAC"); return; }
        s_rate = fl->sampleRate; s_bits = fl->bitsPerSample; ch = fl->channels;
        s_total_frames = fl->totalPCMFrameCount;
        strcpy(s_codec, "FLAC");
    } else {
        mp = heap_caps_malloc(sizeof(drmp3), MALLOC_CAP_8BIT);
        if (!mp || !drmp3_init(mp, rd_cb, mp3_seek_cb, mp3_tell_cb, NULL, NULL, NULL)) {
            free(mp);
            set_error("Failed to parse MP3");
            return;
        }
        s_rate = mp->sampleRate; s_bits = 16; ch = mp->channels;
        s_total_frames = 0;  // MP3: don't scan the whole file, estimate duration from bitrate
        strcpy(s_codec, "MP3");
    }
    s_ch = ch;
    if (s_resume_sec > 0) {
        s_seek_frame = (int64_t)(s_resume_sec * s_rate);
        s_resume_sec = 0;
    }
    s_dec_ready = true;
    s_ready_us = esp_timer_get_time();
    s_ready_bytes = s_ns.consumed;
    ESP_LOGI(TAG, "%s %d Hz / %d bit / %d ch, file %lld bytes, duration %.1f s", s_codec, s_rate, s_bits, ch, s_size,
             s_total_frames ? (double)s_total_frames / s_rate : 0);

    if (!output_set_format(s_rate, s_bits >= 24 ? 24 : 16)) {
        char m[sizeof s_ctype + 80];  // big enough for the type and message, avoids truncation errors under -Os
        snprintf(m, sizeof m, "Unsupported: %d Hz (optical module limit is 96kHz)", s_rate);
        set_error(m);
    } else {
        int32_t *buf = heap_caps_malloc(CHUNK * (ch > 2 ? ch : 2) * sizeof(int32_t), MALLOC_CAP_8BIT);
        int16_t *b16 = mp ? heap_caps_malloc(CHUNK * ch * sizeof(int16_t), MALLOC_CAP_8BIT) : NULL;
        // Finish the lazy reposition the parse may have left (M4A with moov at the tail): after
        // this the transport buffer really holds what the decoder reads next, so the gate below
        // counts playable bytes and not a span that a restart would discard
        ns_reposition(&s_ns);
        // Adaptive startup prebuffer: the format is fully parsed, now wait for the playable-seconds
        // target before the first PCM write. A seek that arrived while buffering is processed by
        // the loop below instead of waiting for the target.
        bool go = prebuffer_wait(PREBUF_START_S) || s_seek_frame >= 0;
        if (go && !s_dec_abort) {
            output_set_active(true);
            s_dec_frame = s_est_f0 = 0;
            s_est_c0 = s_ns.consumed;
            s_last_seen_underruns = output_underruns();
            while (!s_dec_abort) {
                int64_t sk = s_seek_frame;
                if (sk >= 0) {
                    s_seek_frame = -1;
                    s_dec_break = s_dec_abort;
                    output_flush();  // mute first: seeking takes time, don't keep playing old audio from the buffer
                    int64_t t0 = esp_timer_get_time(), c0 = s_ns.consumed;
                    int r0 = s_ns.restarts;
                    bool ok = fl ? drflac_seek_to_pcm_frame(fl, sk) : wv ? drwav_seek_to_pcm_frame(wv, sk)
                            : m4 ? m4a_seek(m4, sk) : drmp3_seek_to_pcm_frame(mp, sk);
                    ESP_LOGI(TAG, "Seek to %.1f s%s: positioning %d ms (%d re-requests, read %lld KB)", (double)sk / s_rate,
                             ok ? "" : " FAILED", (int)((esp_timer_get_time() - t0) / 1000), s_ns.restarts - r0,
                             (s_ns.consumed - c0) / 1024);
                    output_flush();
                    s_seek_us = t0;
                    s_base_frame = sk;
                    s_dec_frame = s_est_f0 = sk;
                    s_est_c0 = s_ns.consumed;
                    output_set_active(true);  // a seek may have cancelled a gate that disabled feeding
                    s_last_seen_underruns = output_underruns();  // the flushes above reset the counter
                    s_pcm_min_ms = s_net_min_kb = -1;  // watermarks are per segment; stalls stay per track
                }
                // Underrun → rebuffer before decoding more (the output is already padding silence)
                gate_res_t g = underrun_gate();
                if (g == GATE_SEEK) continue;  // a seek cancelled the wait: handle it above
                if (g == GATE_STOP) break;     // aborted or the download failed: end this track
                int n;
                int64_t t0 = esp_timer_get_time();
                if (fl) {
                    n = drflac_read_pcm_frames_s32(fl, CHUNK, (drflac_int32 *)buf);
                } else if (wv) {
                    n = drwav_read_pcm_frames_s32(wv, CHUNK, (drwav_int32 *)buf);  // left-aligned to 32 bit, same as FLAC
                } else if (m4) {
                    n = m4a_read(m4, buf, CHUNK);
                } else {
                    n = drmp3_read_pcm_frames_s16(mp, CHUNK, b16);
                    for (int i = 0; i < n * ch; i++) buf[i] = (int32_t)b16[i] << 16;
                }
                if (n <= 0) break;
                to_stereo24(buf, n, ch);
                s_dec_busy_us += esp_timer_get_time() - t0;
                s_dec_frame += n;
                // Watermarks, sampled only once audio has actually played so the prebuffer ramp
                // does not drag the minimums down
                if (output_played_frames() > 0) {
                    int pms = (int)(output_pending_frames() * 1000LL / s_rate);
                    if (s_pcm_min_ms < 0 || pms < s_pcm_min_ms) s_pcm_min_ms = pms;
                    int64_t net = xStreamBufferBytesAvailable(s_net);
                    if (s_ns.stream_pos > s_ns.pos) net += s_ns.stream_pos - s_ns.pos;
                    int nkb = (int)(net / 1024);
                    if (s_net_min_kb < 0 || nkb < s_net_min_kb) s_net_min_kb = nkb;
                }
                // The decode read may have blocked on the network while the output underran: gate
                // BEFORE writing this block, or a ~23 ms blip would leak into the padded silence.
                // The freshly decoded block is kept across the gate and written after it; a seek
                // that happened meanwhile re-enters the loop top, whose flush discards the block.
                g = underrun_gate();
                if (g == GATE_SEEK) continue;
                if (g == GATE_STOP) break;
                output_write(buf, n, &s_dec_break, 0);
            }
            output_set_active(false);
        }
        free(buf);
        free(b16);
    }
    if (fl) drflac_close(fl);
    if (wv) { drwav_uninit(wv); free(wv); }
    m4a_close(m4);
    if (mp) { drmp3_uninit(mp); free(mp); }
}

static void decoder_task(void *arg)
{
    xEventGroupSetBits(s_ev, EV_DEC_IDLE);  // parked and idle before the first start
    while (1) {
        ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
        xEventGroupClearBits(s_ev, EV_DEC_IDLE);
        // A Play may be overtaken by a Stop/SetURI before this task even runs: the abort flag
        // (set by dec_stop before its wait) and the control state are the authority, checked
        // BEFORE anything resets them. Only when both say "play" does a cycle begin.
        if (s_dec_abort || strcmp(player_control_state(), "PLAYING")) {
            xEventGroupSetBits(s_ev, EV_DEC_IDLE);
            continue;
        }
        s_dec_abort = false;
        s_dec_break = false;
        output_flush();
        s_base_frame = 0;
        play_track();
        if (!http_stop()) {
            // The download task is stuck inside a read: do NOT publish EV_DEC_IDLE, so every
            // dec_stop keeps failing and no caller swaps or frees resources it may still use
            ESP_LOGE(TAG, "download task did not stop, decoder keeps EV_DEC_IDLE clear");
            continue;  // the read times out on its own; a later Play retries the handshake
        }
        if (s_dec_abort) {
            xEventGroupSetBits(s_ev, EV_DEC_IDLE);
            continue;  // interrupted by Stop / track change, the caller sets the state
        }
        while (output_pending_frames() > 0 && !s_dec_abort) vTaskDelay(pdMS_TO_TICKS(20));  // wait for the buffer to drain
        if (!s_dec_abort) {
            bool finished = !player_has_error();
            s_finished = finished;
            s_state = "STOPPED";
            ESP_LOGI(TAG, "Playback finished: STOPPED (%s)", finished ? "end of track; waiting for URI" : "error");
            livelab_release(OUT_SRC_DLNA);
        }
        // The cycle also owns the PCM tail and final transport state. Publish idle only
        // after both are settled, so a new Play cannot be overwritten by this cycle.
        xEventGroupSetBits(s_ev, EV_DEC_IDLE);
    }
}

static TaskHandle_t s_dec_task;

// Bounded, verifiable stop: return true only when BOTH the decode task and the download task
// are idle, so a caller may then safely swap or free what they use (s_uri, net buffers). The
// decoder publishes EV_DEC_IDLE only after its own http_stop() took the idle token, so the bit
// now implies the HTTP task is stopped too; the wait must cover the decoder's own bound (5 s)
// plus one HTTP read (HTTP_TIMEOUT_MS) plus slack.
static bool dec_stop(void)
{
    s_dec_abort = true;
    s_dec_break = true;
    output_pause(false);  // unpause first: the decoder may be waiting for the PCM buffer to drain
    output_flush();       // mute immediately: don't keep playing already-decoded old data while waiting for the decoder to stop
    bool ok = xEventGroupWaitBits(s_ev, EV_DEC_IDLE, pdFALSE, pdTRUE,
                                  pdMS_TO_TICKS(HTTP_TIMEOUT_MS + 6000)) & EV_DEC_IDLE;
    output_flush();       // the decoder may have written a bit more before stopping
    return ok;
}

// ---------- Metadata ----------
static void xml_text(const char *m, const char *tag, char *out, size_t n)
{
    out[0] = 0;
    char open[48], close[48];
    snprintf(open, sizeof open, "<%s", tag);
    snprintf(close, sizeof close, "</%s>", tag);
    const char *p = m ? strstr(m, open) : NULL;
    if (!p || !(p = strchr(p, '>'))) return;
    const char *e = strstr(++p, close);
    if (!e) return;
    size_t l = e - p < (int)n - 1 ? e - p : n - 1;
    memcpy(out, p, l);
    out[l] = 0;
    // Unescape common entities
    char *w = out;
    for (char *r = out; *r;) {
        if (!strncmp(r, "&amp;", 5)) { *w++ = '&'; r += 5; }
        else if (!strncmp(r, "&lt;", 4)) { *w++ = '<'; r += 4; }
        else if (!strncmp(r, "&gt;", 4)) { *w++ = '>'; r += 4; }
        else if (!strncmp(r, "&quot;", 6)) { *w++ = '"'; r += 6; }
        else if (!strncmp(r, "&apos;", 6)) { *w++ = '\''; r += 6; }
        else *w++ = *r++;
    }
    *w = 0;
}

// ---------- Public interface (called from the HTTP server task) ----------
static uint8_t *s_net_store;  // storage for the compressed-data buffer; freed before OTA, reallocated on next playback

static void net_alloc(void)
{
    if (s_net_store) return;
    size_t cap = NET_BUF;
    s_net_store = heap_caps_malloc(cap + 1, MALLOC_CAP_SPIRAM);
    if (!s_net_store) { cap = 64 * 1024; s_net_store = heap_caps_malloc(cap + 1, MALLOC_CAP_8BIT); }
    s_net = xStreamBufferCreateStatic(cap, 1, s_net_store, &s_net_struct);
    s_net_cap = cap - 1;  // a FreeRTOS stream buffer holds size-1 bytes; the gate must never wait for more
}

void player_init(void)
{
    s_mx = xSemaphoreCreateMutex();
    s_ev = xEventGroupCreate();
    s_http_start = xSemaphoreCreateBinary();
    s_http_idle = xSemaphoreCreateBinary();
    xSemaphoreGive(s_http_idle);
    net_alloc();
    TaskHandle_t http_handle = NULL;
    bool http_ok = xTaskCreatePinnedToCoreWithCaps(http_task, "http_dl", 6144, NULL, 6, &http_handle, 0, MALLOC_CAP_SPIRAM) == pdTRUE;  // stack in PSRAM; decode and output task stacks stay in internal RAM (fast)
    bool dec_ok = xTaskCreatePinnedToCore(decoder_task, "decoder", 16384, NULL, 7, &s_dec_task, CONFIG_FREERTOS_NUMBER_OF_CORES - 1) == pdTRUE;
    if (!http_ok || !dec_ok) ESP_LOGE(TAG, "player task creation failed (http=%d dec=%d)", http_ok, dec_ok);
}

bool player_set_uri(const char *uri, const char *meta)
{
    if (!dec_stop()) {
        // Last resort (should not happen: the handshake is bounded and the http task aborts
        // within one read): touching s_uri or the buffers while a task is still in them would
        // be a use-after-free, so leave everything as it is and report the failure to the caller
        ESP_LOGE(TAG, "Player did not stop in time, keeping the current track");
        return false;
    }
    xSemaphoreTake(s_mx, portMAX_DELAY);
    free(s_uri);
    s_uri = strdup(uri ? uri : "");
    xml_text(meta, "dc:title", s_title, sizeof s_title);
    xml_text(meta, "upnp:artist", s_artist, sizeof s_artist);
    xml_text(meta, "upnp:album", s_album, sizeof s_album);
    xml_text(meta, "upnp:albumArtURI", s_art, sizeof s_art);
    const char *h = strstr(s_uri, "://");
    h = h ? h + 3 : s_uri;
    size_t l = strcspn(h, "/:?");
    snprintf(s_host, sizeof s_host, "%.*s", (int)(l < 63 ? l : 63), h);
    s_error[0] = 0;
    s_codec[0] = 0;
    s_etag[0] = 0;  // a new URI is a new resource: the old validator must not be reused
    s_rate = s_bits = s_ch = 0;
    s_total_frames = 0;
    s_size = -1;
    s_downloaded = 0;
    s_ns.consumed = 0;
    s_ns.restarts = 0;
    s_start_ms = -1;
    s_seek_frame = -1;  // NetEase sends Seek(0) before pushing a new track; must not carry over to the new track
    s_resume_sec = 0;
    s_restored = false;
    s_finished = false;
    xSemaphoreGive(s_mx);
    s_state = "STOPPED";
    ESP_LOGI(TAG, "New track: %s - %s (%s)", s_title, s_artist, s_host);
    return true;
}

static void start_decode(void);  // defined after player_play, shared by both Play paths

void player_play(bool allow_replay)
{
    const char *state = player_control_state();
    if (!allow_replay && player_finished()) {
        ESP_LOGI(TAG, "Ignoring Play after end of track; waiting for SetAVTransportURI");
        return;
    }
    if (s_restored) {  // pause restored after reboot: start as if stopped, from the remembered position
        s_restored = false;
        s_state = state = "STOPPED";
    }
    if (!strcmp(state, "PAUSED_PLAYBACK")) {
        if (output_source() != OUT_SRC_DLNA) livelab_take(OUT_SRC_DLNA);
        if (xEventGroupGetBits(s_ev) & EV_DEC_IDLE) {
            start_decode();  // the decoder never started this track (a Stop raced the start): start it now
        } else {
            output_pause(false);
            s_state = "PLAYING";  // the buffering gate waits on this state, so resuming is automatic
        }
        return;
    }
    if (!strcmp(state, "STOPPED") && s_uri && *s_uri) start_decode();
}

// Common tail of both Play paths: the state must be set and the decoder claimed busy BEFORE the
// notification, so a Stop/SetURI arriving right after cannot slip through an idle-looking handshake
static void start_decode(void)
{
    if (!dec_stop()) {  // last resort (the handshake is bounded, so this should not happen)
        ESP_LOGE(TAG, "Player tasks did not stop in time, Play refused");
        s_state = "STOPPED";
        return;
    }
    s_finished = false;
    s_dec_abort = false;  // ours to give away now; the decoder re-checks state and flag on wake
    s_dec_break = false;
    net_alloc();  // the buffer was freed if an OTA update failed
    livelab_take(OUT_SRC_DLNA);  // latest source wins: pause AirPlay, disconnect Bluetooth
    s_play_us = esp_timer_get_time();
    s_start_ms = -1;
    s_state = "PLAYING";
    s_buffering = true;  // connecting and parsing are also buffering: TRANSITIONING until audio flows
    xEventGroupClearBits(s_ev, EV_DEC_IDLE);  // claim busy before the notify: a Stop must wait for us
    xTaskNotifyGive(s_dec_task);
}

void player_pause(void)
{
    if (!strcmp((const char *)s_state, "PLAYING")) {
        output_pause(true);
        // State only: the buffering gate waits on the control state, so a Pause also suspends it
        // (and a Play racing right after a SetURI cannot be clobbered by any flag reset)
        s_state = "PAUSED_PLAYBACK";
    }
}

void player_stop(void)
{
    s_restored = false;
    s_state = "STOPPED";  // report immediately; the handshake below only reclaims the tasks
    if (dec_stop()) livelab_release(OUT_SRC_DLNA);
    else ESP_LOGE(TAG, "Player did not stop in time, keeping the DLNA output claim");
}

void player_seek(double sec)
{
    if (s_restored && sec >= 0) { s_resume_sec = sec; return; }  // not started yet: remember it, Play starts from here
    if (s_rate <= 0 || sec < 0) return;
    output_reset_timing();  // isolate this seek from startup / clock-reconfiguration pauses
    // Set the interrupt before the target: the other way round, the decoder may finish the seek between the two statements and clear the interrupt, and the leftover interrupt would drop a block of good audio
    s_dec_break = true;  // the decoder may be stuck waiting for buffer space; make it handle the seek right away
    s_seek_frame = (int64_t)(sec * s_rate);
}

const char *player_state(void)
{
    // While buffering (startup gate or after an underrun) the transport is on its way to
    // PLAYING: report TRANSITIONING instead of claiming PLAYING with no audible output.
    // Control-plane logic must use player_control_state(), which reports the raw state.
    if ((s_buffering || output_buffering()) && !strcmp((const char *)s_state, "PLAYING")) return "TRANSITIONING";
    return (const char *)s_state;
}

const char *player_control_state(void) { return (const char *)s_state; }

static void update_start_ms(void)
{
    if (s_seek_us && output_first_audio_us() > s_seek_us) {
        ESP_LOGI(TAG, "Seek to audio %d ms", (int)((output_first_audio_us() - s_seek_us) / 1000));
        s_seek_us = 0;
    }
    if (s_start_ms < 0 && s_dec_ready && output_source() == OUT_SRC_DLNA && output_first_audio_us() > 0 && s_play_us > 0) {
        s_start_ms = (output_first_audio_us() - s_play_us) / 1000;
        ESP_LOGI(TAG, "Start-up latency %d ms (Play received to first audible frame)", s_start_ms);
        ESP_LOGI(TAG, "Start-up phases: headers %d ms, file header parse %d ms (read %lld KB, %d re-requests), buffer to audio %d ms",
                 (int)((s_hdr_us - s_play_us) / 1000), (int)((s_ready_us - s_hdr_us) / 1000), s_ready_bytes / 1024,
                 s_ns.restarts, (int)((output_first_audio_us() - s_ready_us) / 1000));
    }
}

bool player_has_error(void) { return s_error[0] != 0; }
bool player_finished(void) { return s_finished; }

void player_suspend_for_ota(void)
{
    bool had = s_uri && *s_uri;
    double pos = player_position();
    // Stop download and decoding: if playing during OTA, download and upload fight over WiFi and
    // the upload times out. On a failed handshake the buffer cannot be freed either (a task may
    // still hold it): OTA proceeds with the PSRAM cost instead of freeing a live buffer
    if (dec_stop()) {
        s_rate = 0;
        heap_caps_free(s_net_store);  // free 1.5 MB of PSRAM so the whole firmware image fits in memory (fast)
        s_net_store = NULL;
    } else {
        ESP_LOGE(TAG, "Player did not stop in time before OTA, keeping the buffer");
    }
    if (had && !player_finished()) player_restore_paused(pos);  // active track can resume after OTA
    ESP_LOGI(TAG, "Stopped playback before OTA, freed buffer, position %.1f s", pos);
}

void player_restore_paused(double sec)
{
    s_resume_sec = sec;
    s_restored = true;
    s_state = "PAUSED_PLAYBACK";
}

double player_position(void)
{
    update_start_ms();
    if (s_rate <= 0) return s_resume_sec;
    return (double)(s_base_frame + (int64_t)output_played_frames()) / s_rate;
}

double player_duration(void)
{
    if (s_rate <= 0) return 0;
    if (s_total_frames > 0) return (double)s_total_frames / s_rate;
    // Unknown (MP3): convert remaining bytes to duration using the decoder's "decoded frames / bytes read" ratio
    int64_t df = s_dec_frame - s_est_f0, dc = s_ns.consumed - s_est_c0;
    if (s_size > 0 && df > s_rate && dc > 0)
        return ((double)s_est_f0 + (double)(s_size - s_est_c0) * df / dc) / s_rate;
    return 0;
}

void player_get_info(player_info_t *o)
{
    memset(o, 0, sizeof *o);
    update_start_ms();
    xSemaphoreTake(s_mx, portMAX_DELAY);
    o->state = player_state();  // composed: TRANSITIONING while the decoder buffers
    strlcpy(o->title, s_title, sizeof o->title);
    strlcpy(o->artist, s_artist, sizeof o->artist);
    strlcpy(o->album, s_album, sizeof o->album);
    strlcpy(o->art, s_art, sizeof o->art);
    strlcpy(o->codec, s_codec, sizeof o->codec);
    strlcpy(o->error, s_error, sizeof o->error);
    strlcpy(o->host, s_host, sizeof o->host);
    xSemaphoreGive(s_mx);
    o->lossless = !strcmp(o->codec, "FLAC") || !strcmp(o->codec, "WAV");
    o->sample_rate = s_rate;
    o->bits = s_bits;
    o->channels = s_ch;
    o->duration = player_duration();
    o->position = player_position();
    o->file_size = s_size;
    o->downloaded = s_downloaded;
    o->consumed = s_ns.consumed;
    o->buf_bytes = s_net_store ? xStreamBufferBytesAvailable(s_net) : 0;
    o->buf_cap = s_net_store ? xStreamBufferBytesAvailable(s_net) + xStreamBufferSpacesAvailable(s_net) : 0;
    o->pcm_ms = s_rate > 0 ? output_pending_frames() * 1000LL / s_rate : 0;
    o->avg_kbps = (o->duration > 0 && s_size > 0) ? (int)(s_size * 8 / o->duration / 1000) : 0;
    o->underruns = output_underruns();
    o->dma_underruns = output_dma_underruns();
    o->start_ms = s_start_ms;
    o->restarts = s_ns.restarts;
    // Stall metrics are measured by the output (audible-gap accounting, per track: the counters
    // survive seeks and reset only with output_reset_stalls() at a new track)
    o->stalls = output_gap_count();
    o->missed_ms = (int)(output_gap_total_us() / 1000);
    o->max_missed_ms = (int)(output_gap_max_us() / 1000);
    o->pcm_min_ms = s_pcm_min_ms;
    o->net_min_kb = s_net_min_kb;
    o->net_wait_ms = (int)(s_net_wait_us / 1000);
    o->buf_wait_ms = (int)(s_buf_wait_us / 1000);
    o->buf_target_ms = s_buf_target_ms;
    // Decode-path share: decode-call time over the plain wall interval. The HTTP task's network
    // and backpressure waits overlap this interval and are NOT subtracted (they are reported
    // separately) — the label in the UI says so
    static int64_t last_busy, last_t;  // only called by web polling, single-threaded
    int64_t now = esp_timer_get_time(), busy = s_dec_busy_us;
    if (last_t && now > last_t) o->dec_load = (int)((busy - last_busy) * 100 / (now - last_t));
    last_busy = busy;
    last_t = now;
}

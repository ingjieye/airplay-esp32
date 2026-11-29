// Player: DLNA control entry points + playback info (for the web front end)
#pragma once
#include <stdbool.h>
#include <stdint.h>

typedef struct {
    const char *state;          // DLNA transport state: NO_MEDIA_PRESENT / STOPPED / PLAYING / PAUSED_PLAYBACK / TRANSITIONING
    char title[128], artist[128], album[128], art[300];
    char codec[8];              // "FLAC" / "MP3" / ""
    bool lossless;
    int sample_rate, bits, channels;
    double duration, position;  // seconds
    int64_t file_size, downloaded, consumed;
    int buf_bytes, buf_cap;     // compressed-data buffer
    int pcm_ms;                 // PCM buffer duration
    int avg_kbps;
    uint32_t underruns;         // short 192-frame output blocks since the last flush (per segment)
    uint32_t dma_underruns;     // missed hardware DMA descriptors in this track
    int start_ms;               // latency from Play received to first audible frame
    int restarts;               // number of HTTP re-requests
    int stalls;                 // audible-gap events in the track (survives seeks, reset at a new track)
    int missed_ms;              // cumulative missing-audio (silence-padded) time in the track
    int max_missed_ms;          // longest single gap in the track
    int pcm_min_ms, net_min_kb; // lowest PCM / compressed-buffer watermark while audio played (-1 = none yet)
    int net_wait_ms, buf_wait_ms; // HTTP task time waiting for socket data / blocked by backpressure
    int buf_target_ms;          // prebuffer target currently being waited for (0 = not buffering)
    int dec_load;               // decode-call time over the plain wall interval, network waits included (between two queries)
    char error[96];
    char host[64];              // audio source host
} player_info_t;

void player_init(void);
bool player_set_uri(const char *uri, const char *meta);  // false when the running track could not be stopped in time
void player_play(bool allow_replay);  // only a local Play can restart a finished URI without submitting it again
void player_pause(void);
void player_stop(void);
void player_seek(double seconds);
// Used when restoring a track after reboot: state becomes PAUSED_PLAYBACK, next Play starts from this position (invalidated by track change or stop)
void player_restore_paused(double seconds);
// Call before OTA: stop download and decoding, free the compressed-data buffer, set state to paused (track and position kept)
void player_suspend_for_ota(void);
bool player_has_error(void);  // current track failed (cleared on track change or a new Play)
bool player_finished(void);   // current track reached its natural end and is waiting for a URI
// player_state() reports TRANSITIONING while the decoder buffers (prebuffer or rebuffer);
// player_control_state() reports the raw control state for logic that must not see the overlay
const char *player_state(void);
const char *player_control_state(void);
double player_position(void);
double player_duration(void);
void player_get_info(player_info_t *out);
